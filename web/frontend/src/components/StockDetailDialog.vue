<template>
    <el-dialog
        :model-value="visible"
        :title="currentStock ? `${currentStock.name} (${currentStock.ts_code})` : '股票明细'"
        width="70vw"
        top="2vh"
        draggable
        @close="onClose"
        class="stock-detail-dlg"
    >
        <!-- Stock selector when no stock prop -->
        <div v-if="!props.stock" style="margin-bottom: 16px;">
            <StockSearch
                mode="holdings"
                :holdings-list="holdingsList"
                v-model="selectedStock"
                placeholder="搜索持仓股票查看明细…"
            />
        </div>

        <template v-if="currentStock">
            <!-- Header Stats Row 1 -->
            <div class="detail-header">
                <div class="stat-card">
                    <div class="stat-label">现价</div>
                    <div class="stat-value">¥{{ livePrice ?? currentStock.price ?? currentStock.latest ?? currentStock.current_price }}</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">浮动盈亏</div>
                    <div class="stat-value" :class="(liveProfit ?? currentStock.profit) >= 0 ? 'text-red' : 'text-green'">
                        ¥{{ (liveProfit ?? currentStock.profit)?.toLocaleString() }}
                    </div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">持股天数</div>
                    <div class="stat-value">{{ summary?.holding_days || 0 }}天</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">个股仓位</div>
                    <div class="stat-value">{{ ((currentStock.actual_weight || 0) * 100).toFixed(2) }}%</div>
                </div>
            </div>
            <!-- Header Stats Row 2 -->
            <div class="detail-header">
                <div class="stat-card">
                    <div class="stat-label">实现盈亏</div>
                    <div class="stat-value" :class="(summary?.realized_pnl || 0) >= 0 ? 'text-red' : 'text-green'">
                        ¥{{ summary?.realized_pnl?.toLocaleString() || 0 }}
                    </div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">累计分红</div>
                    <div class="stat-value">¥{{ summary?.total_dividend?.toLocaleString() || 0 }}</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">交易费用</div>
                    <div class="stat-value">¥{{ summary?.total_fees?.toLocaleString() || 0 }}</div>
                </div>
                <div class="stat-card">
                    <div class="stat-label">持仓数量</div>
                    <div class="stat-value">{{ summary?.current_quantity || currentStock.quantity || 0 }}</div>
                </div>
            </div>

            <!-- Charts & Transactions Tabs -->
            <el-tabs v-model="activeTab" type="card" style="margin-top: 16px;">
                <el-tab-pane label="K线 · RPS · PB" name="kline">
                    <template v-if="klineData.length > 0">
                        <div ref="klineChartRef" style="width: 100%; height: 270px;"></div>
                        <div class="dlg-rps-toolbar">
                            <div class="dlg-rps-left">
                                <span class="dlg-rps-title" title="陶博士欧奈尔股价相对强度（剔除上市未满一年新股，前复权涨幅横截面排名 0~100）">RPS强度</span>
                                <button
                                    v-for="p in ALL_RPS_PERIODS"
                                    :key="p"
                                    type="button"
                                    class="dlg-rps-pill"
                                    :class="{ 'is-active': rpsActivePeriods.includes(p) }"
                                    :style="rpsActivePeriods.includes(p) ? { borderColor: RPS_PERIOD_META[p].color, color: RPS_PERIOD_META[p].color } : undefined"
                                    @click="toggleRpsPeriod(p)"
                                >{{ p }}</button>
                                <span class="dlg-rps-sep"></span>
                                <span class="dlg-rps-m-lbl">红线M</span>
                                <button
                                    v-for="m in RPS_THRESHOLD_OPTIONS"
                                    :key="m"
                                    type="button"
                                    class="dlg-rps-pill dlg-rps-pill--m"
                                    :class="{ 'is-active': rpsThreshold === m }"
                                    @click="setRpsThreshold(m)"
                                >{{ m }}</button>
                            </div>
                            <div v-if="latestRps" class="dlg-rps-latest">
                                <span
                                    v-for="p in rpsActivePeriods"
                                    :key="p"
                                    class="dlg-rps-kv"
                                    :class="{ 'is-strong': latestRpsVal(p) != null && latestRpsVal(p)! >= rpsThreshold }"
                                ><small>{{ p }}:</small>{{ latestRpsVal(p) != null ? latestRpsVal(p)!.toFixed(1) : '—' }}</span>
                            </div>
                        </div>
                        <div ref="rpsChartRef" style="width: 100%; height: 140px;"></div>
                        <div ref="pbSubChartRef" style="width: 100%; height: 145px; border-top: 1px dashed var(--border-color);"></div>
                    </template>
                    <el-empty v-else description="无K线数据 (market.db)" />
                </el-tab-pane>
                <el-tab-pane label="估值走势" name="valuation">
                    <div v-if="valuationData.length > 0" ref="valuationChartRef" style="width: 100%; height: 350px;"></div>
                    <el-empty v-else description="无估值数据 (daily_snapshot)" />
                </el-tab-pane>
                <!-- lazy：默认隐藏态下 el-table 计算 fixed 偏移会出错导致切过去后列重叠，
                     懒挂载使其首次激活时才渲染、按可见宽度正确布局 -->
                <el-tab-pane label="交易记录" name="transactions" lazy>
                    <div style="display:flex; justify-content:flex-end; margin-bottom:8px;">
                        <button class="trans-btn" @click="rebuildHolding" :disabled="rebuildLoading">
                            {{ rebuildLoading ? '计算中…' : '⟳ 重新计算持仓' }}
                        </button>
                    </div>
                    <el-table :data="transactions" size="small" max-height="300">
                        <el-table-column prop="date" label="日期" width="110" />
                        <el-table-column prop="trans_type" label="类型" width="70">
                            <template #default="scope">
                                <el-tag size="small" :type="getTransTagType(scope.row.trans_type)">
                                    {{ getTransLabel(scope.row.trans_type) }}
                                </el-tag>
                            </template>
                        </el-table-column>
                        <el-table-column prop="price" label="价格" width="80" />
                        <el-table-column prop="amount" label="数量" width="80">
                            <template #default="scope">{{ Math.abs(scope.row.amount) }}</template>
                        </el-table-column>
                        <el-table-column prop="total_amt" label="金额" width="100">
                            <template #default="scope">¥{{ scope.row.total_amt?.toLocaleString() }}</template>
                        </el-table-column>
                        <el-table-column label="佣金" width="88">
                            <template #default="scope">
                                <span
                                    v-if="scope.row.fee != null"
                                    :title="scope.row.fee_source === 'confirmed' && scope.row.est_fee != null ? `券商正式确认（原暂估 ¥${Number(scope.row.est_fee).toFixed(2)}）` : ''"
                                >
                                    {{ Number(scope.row.fee).toFixed(2) }}
                                    <span
                                        v-if="scope.row.fee_source === 'estimated' && (scope.row.trans_type === 'BUY' || scope.row.trans_type === 'SELL')"
                                        class="fee-est-badge"
                                        title="暂估税费，导入券商正式流水后将自动核销替换"
                                    >估</span>
                                </span>
                            </template>
                        </el-table-column>
                        <el-table-column label="印花税" width="88">
                            <template #default="scope">
                                <span
                                    v-if="scope.row.stamp_tax != null"
                                    :title="scope.row.fee_source === 'confirmed' && scope.row.est_stamp_tax != null ? `券商正式确认（原暂估 ¥${Number(scope.row.est_stamp_tax).toFixed(2)}）` : ''"
                                >
                                    {{ Number(scope.row.stamp_tax).toFixed(2) }}
                                    <span
                                        v-if="scope.row.fee_source === 'estimated' && scope.row.trans_type === 'SELL'"
                                        class="fee-est-badge"
                                        title="暂估税费，导入券商正式流水后将自动核销替换"
                                    >估</span>
                                </span>
                            </template>
                        </el-table-column>
                        <el-table-column prop="remarks" label="备注" min-width="80" />
                        <!-- 弹窗宽 70vw，8 列无需 sticky 固定列即可完整排布；
                             移除 fixed="right" 彻底杜绝隐藏态挂载导致的偏移重叠 -->
                        <el-table-column label="操作" width="126">
                            <template #default="{ row }">
                                <div class="trans-action-group">
                                    <button class="trans-btn" @click="openRerecord(row)">修改</button>
                                    <button class="trans-btn trans-btn--danger" @click="deleteTransaction(row)">删除</button>
                                </div>
                            </template>
                        </el-table-column>
                    </el-table>
                </el-tab-pane>

                <el-tab-pane label="AI分析" name="ai">
                    <div style="padding: 12px 0; display: flex; align-items: center; gap: 8px;">
                        <el-button
                            v-if="!aiAnalyzing"
                            size="small"
                            type="primary"
                            :disabled="!currentStock"
                            @click="runAiAnalysis(currentStock!.ts_code, currentStock!.name)"
                        >开始分析</el-button>
                        <el-button v-else size="small" type="danger" @click="stopAnalysis">停止</el-button>
                    </div>
                    <div v-if="aiError" style="color: var(--el-color-danger); font-size: 13px; padding: 4px 0;">{{ aiError }}</div>
                    <pre v-if="aiResult" class="ai-result">{{ aiResult }}</pre>
                    <div v-if="aiAnalyzing && !aiResult" style="color: var(--el-color-info); font-size: 13px; padding: 4px 0;">正在分析中，请稍候（模型冷启动约 1-2 分钟）...</div>
                </el-tab-pane>
            </el-tabs>
        </template>
        <el-empty v-else description="请先选择股票" />

        <!-- Resize grip -->
        <div class="resize-grip" @mousedown="startResize">⟋</div>
    </el-dialog>

    <!-- Edit dialog (pre-filled TradeDialog, atomic PUT replace) -->
    <TradeDialog
        v-model:visible="rerecordVisible"
        :stock="currentStock"
        :type="rerecordType"
        :prefill-form="rerecordPrefill"
        :edit-transaction-id="editingTransactionId"
        @success="onRerecordSuccess"
    />
</template>

<script setup lang="ts">
import { ref, computed, watch, onBeforeUnmount } from 'vue'
import api, { userMessage } from '../api'
import echarts, { type ECharts } from '../utils/echarts'
import { ElMessage, ElMessageBox } from 'element-plus'
import StockSearch from './StockSearch.vue'
import TradeDialog from './TradeDialog.vue'
import { useAiAnalysis } from '../composables/useAiAnalysis'
import {
    ALL_RPS_PERIODS,
    RPS_PERIOD_META,
    RPS_THRESHOLD_OPTIONS,
    buildRpsChartOption,
    type RpsPeriod,
    type RpsPoint,
} from '../utils/rpsChart'

const { aiAnalyzing, aiResult, aiError, runAiAnalysis, stopAnalysis } = useAiAnalysis()

const getCssVar = (name: string) =>
  getComputedStyle(document.documentElement).getPropertyValue(name).trim()
import { useAccountStore } from '../stores/account'
import { storeToRefs } from 'pinia'

const props = defineProps<{
    visible: boolean
    stock?: any
    holdingsList?: any[]
}>()
const emit = defineEmits(['update:visible', 'transactionChanged'])

const store = useAccountStore()
const { currentAccountId } = storeToRefs(store)

const selectedStock = ref<any>(null)
const currentStock = computed(() => selectedStock.value || props.stock || null)

const activeTab = ref('kline')
const summary = ref<any>(null)
// Live price fetched after each loadStockDetail, used to override stale props.stock snapshot
const livePrice = ref<number | null>(null)
const liveProfit = computed(() => {
    if (livePrice.value == null || !summary.value || summary.value.current_quantity == null) return null
    const qty = summary.value.current_quantity
    // 与外层持仓表「盈亏」完全同口径：净投入成本（分红/卖出冲减后的 total_cost），
    // 而非未经分红冲减的 avg_cost。行数据带 total_cost 时按 price*qty - total_cost；
    // 线上 holdings 行未带该字段时，退回同一口径的 cost（= holdings.total_cost / quantity）。
    if (currentStock.value?.total_cost != null) {
        return livePrice.value * qty - currentStock.value.total_cost
    }
    const cost = currentStock.value?.cost ?? summary.value.avg_cost ?? 0
    return (livePrice.value - cost) * qty
})
const transactions = ref<any[]>([])
const klineData = ref<any[]>([])
const rpsData = ref<RpsPoint[]>([])
const valuationData = ref<any[]>([])
const rpsActivePeriods = ref<RpsPeriod[]>([50, 120, 250])
const rpsThreshold = ref<number>(90)
const latestRps = computed<RpsPoint | null>(() =>
    rpsData.value.length > 0 ? (rpsData.value[rpsData.value.length - 1] ?? null) : null
)
const latestRpsVal = (p: RpsPeriod): number | null => {
    const rec = latestRps.value
    if (!rec) return null
    const v = rec[RPS_PERIOD_META[p].field]
    return typeof v === 'number' && Number.isFinite(v) ? v : null
}

const klineChartRef = ref<HTMLElement | null>(null)
const rpsChartRef = ref<HTMLElement | null>(null)
const pbSubChartRef = ref<HTMLElement | null>(null)
const valuationChartRef = ref<HTMLElement | null>(null)
let klineChart: ECharts | null = null
let rpsChart: ECharts | null = null
let pbSubChart: ECharts | null = null
let valuationChart: ECharts | null = null
let resizeObserver: ResizeObserver | null = null

// Auto-resize charts when dialog dimensions change
const setupResizeObserver = () => {
    if (resizeObserver) resizeObserver.disconnect()
    resizeObserver = new ResizeObserver(() => {
        klineChart?.resize()
        rpsChart?.resize()
        pbSubChart?.resize()
        valuationChart?.resize()
    })
    const dlg = document.querySelector('.stock-detail-dlg .el-dialog') as HTMLElement
        || document.querySelector('.stock-detail-dlg') as HTMLElement
    if (dlg) resizeObserver.observe(dlg)
}

onBeforeUnmount(() => {
    stopAnalysis()
    clearData()
    resizeObserver?.disconnect()
})

const clearData = () => {
    summary.value = null
    livePrice.value = null
    transactions.value = []
    klineData.value = []
    rpsData.value = []
    valuationData.value = []
    klineChart?.dispose()
    klineChart = null
    rpsChart?.dispose()
    rpsChart = null
    pbSubChart?.dispose()
    pbSubChart = null
    valuationChart?.dispose()
    valuationChart = null
}

const loadStockDetail = async (stock: any) => {
    if (!stock || !currentAccountId.value) return
    activeTab.value = 'kline'

    try {
        const code = stock.ts_code
        const [summaryRes, transRes, klineRes, rpsRes, valuationRes] = await Promise.all([
            api.get(`/api/stock-summary/${currentAccountId.value}/${code}`),
            api.get(`/api/transactions/${currentAccountId.value}?ts_code=${code}`),
            api.get(`/api/stocks/kline/${code}?days=10000`).catch(() => null),
            api.get(`/api/stocks/rps/${code}?days=10000`).catch(() => null),
            api.get(`/api/stocks/valuation/${code}?days=10000`).catch(() => null),
        ])

        if (summaryRes.data.status === 'success') summary.value = summaryRes.data.data
        if (transRes.data.status === 'success') transactions.value = transRes.data.data
        if (rpsRes?.data?.status === 'success' && Array.isArray(rpsRes.data.data)) rpsData.value = rpsRes.data.data
        if (valuationRes?.data?.status === 'success' && Array.isArray(valuationRes.data.data)) valuationData.value = valuationRes.data.data
        if (klineRes?.data?.status === 'success') {
            klineData.value = klineRes.data.data
            setTimeout(() => initKlineChart(), 100)
        }

        // Fetch live price (non-blocking, best-effort) to update stale stats
        api.get(`/api/stocks/info/${code}`).then(res => {
            // 严禁用 0 覆盖外层传入的有效 currentStock.price（后端无 Token/无行情时返回 0）
            if (res.data?.status === 'success' && res.data.data?.price != null && res.data.data.price > 0) {
                livePrice.value = res.data.data.price
            }
        }).catch(() => {})
    } catch (e) {
        console.error(e)
    }
}

watch(() => props.visible, async (val) => {
    if (val && props.stock) {
        await loadStockDetail(props.stock)
        setTimeout(setupResizeObserver, 300)
    }
    if (!val) {
        selectedStock.value = null
        clearData()
    }
})

watch(selectedStock, async (stock) => {
    // 切换股票时同步清空 AI 面板，避免上一只股票的结论留存
    stopAnalysis()
    aiResult.value = ''
    aiError.value = ''
    if (stock) {
        clearData()
        await loadStockDetail(stock)
        setTimeout(setupResizeObserver, 300)
    }
})

// ── Rebuild holding ──
const rebuildLoading = ref(false)

const rebuildHolding = async () => {
    if (!currentStock.value || !currentAccountId.value) return
    rebuildLoading.value = true
    try {
        const res = await api.post(
            `/api/holdings/${currentAccountId.value}/${currentStock.value.ts_code}/rebuild`
        )
        if (res.data.status === 'success') {
            ElMessage.success(`持仓已重新计算：${res.data.quantity} 股，成本价 ¥${res.data.cost_price}`)
            if (currentStock.value) await loadStockDetail(currentStock.value)
            emit('transactionChanged')
        }
    } catch (e: any) {
        ElMessage.error(userMessage(e, '重新计算失败'))
    } finally {
        rebuildLoading.value = false
    }
}

// ── Transaction actions ──
const rerecordVisible = ref(false)
const rerecordType = ref<'BUY' | 'SELL' | 'SPLIT' | 'RIGHTS' | 'DIVIDEND' | 'DIVIDEND_TAX' | 'TRANSFER_OUT'>('BUY')
const rerecordPrefill = ref<{ price: number; amount: number; date: string; remarks: string } | undefined>(undefined)
const editingTransactionId = ref<number | null>(null)

// 关闭修改弹窗即退出编辑模式，避免下次「新增」误走 PUT
watch(rerecordVisible, (visible) => {
    if (!visible) editingTransactionId.value = null
})

const deleteTransaction = async (row: any) => {
    try {
        await ElMessageBox.confirm(
            `确认删除这条 ${getTransLabel(row.trans_type)} 记录（${row.date}，¥${row.price} × ${Math.abs(row.amount)} 股）？此操作会反向恢复持仓和资金。`,
            '删除交易记录',
            { confirmButtonText: '确认删除', cancelButtonText: '取消', type: 'warning' }
        )
        const res = await api.delete(`/api/transactions/${row.id}`)
        // 历史不完整（快照持仓）时后端只冲销资金、不重算持仓，需提示用户手工核对
        if (res.data?.holdings_rebuilt === false) {
            ElMessage({ type: 'warning', message: res.data.warning, duration: 0, showClose: true })
        } else {
            ElMessage.success('已删除，持仓已自动还原')
        }
        if (currentStock.value) await loadStockDetail(currentStock.value)
        emit('transactionChanged')
    } catch (e: any) {
        if (e === 'cancel' || e === 'close') return
        ElMessage.error(userMessage(e, '删除失败'))
    }
}

// 原子修改：不再「先删除再补录」。直接打开预填 TradeDialog（editTransactionId 模式），
// 提交走 PUT /api/transactions/{id} 在同一事务内校验-更新-重放；
// 取消或失败时原记录完好保留，也彻底消除了删除早期买入导致后续卖出超卖的 409 死锁。
const openRerecord = (row: any) => {
    editingTransactionId.value = row.id
    rerecordType.value = row.trans_type as typeof rerecordType.value
    rerecordPrefill.value = {
        price: Math.abs(row.price),
        amount: Math.abs(row.amount),
        date: row.date,
        remarks: row.remarks || ''
    }
    rerecordVisible.value = true
}

const onRerecordSuccess = async () => {
    if (currentStock.value) await loadStockDetail(currentStock.value)
    emit('transactionChanged')
}

const getTransTagType = (type: string) => {
    const map: Record<string, string> = { BUY: 'success', SELL: 'warning', SPLIT: 'primary', RIGHTS: '', DIVIDEND: 'danger', DIVIDEND_TAX: 'info', TRANSFER_OUT: 'info' }
    return map[type] || 'info'
}

const getTransLabel = (type: string) => {
    const map: Record<string, string> = { BUY: '买入', SELL: '卖出', SPLIT: '送股', RIGHTS: '配股', DIVIDEND: '分红', DIVIDEND_TAX: '扣税', TRANSFER_OUT: '转出' }
    return map[type] || type
}

watch(activeTab, (tab) => {
    if (tab === 'valuation' && valuationData.value.length > 0) setTimeout(() => initValuationChart(), 100)
    else if (tab === 'kline' && klineData.value.length > 0) setTimeout(() => initKlineChart(), 100)
})

const getDlgZoomIndices = () => {
    const total = klineData.value.length
    const fallbackStart = Math.max(0, total - 252)
    const fallbackEnd = Math.max(0, total - 1)
    if (!klineChart) return { startIdx: fallbackStart, endIdx: fallbackEnd }
    const opt: any = klineChart.getOption()
    const dz = opt?.dataZoom?.[0]
    if (dz && typeof dz.startValue === 'number' && typeof dz.endValue === 'number') {
        return { startIdx: Math.round(dz.startValue), endIdx: Math.round(dz.endValue) }
    }
    return { startIdx: fallbackStart, endIdx: fallbackEnd }
}

const renderDlgRpsChart = (startIdx?: number, endIdx?: number) => {
    if (!rpsChartRef.value || klineData.value.length === 0) return
    const dates = klineData.value.map((d: any) => d.date)
    const range = startIdx != null && endIdx != null ? { startIdx, endIdx } : getDlgZoomIndices()
    if (!rpsChart) {
        rpsChart = echarts.init(rpsChartRef.value as HTMLDivElement)
        rpsChart.group = 'dlg-linked-group'
    }
    rpsChart.setOption(
        buildRpsChartOption({
            dates,
            rpsData: rpsData.value,
            activePeriods: rpsActivePeriods.value,
            threshold: rpsThreshold.value,
            startValue: range.startIdx,
            endValue: range.endIdx,
            gridLeft: 60,
            gridRight: 30,
            highlightColor: getCssVar('--danger-color') || '#ef4444',
        }),
        true
    )
}

const toggleRpsPeriod = (p: RpsPeriod) => {
    const cur = rpsActivePeriods.value
    if (cur.includes(p)) {
        if (cur.length <= 1) return
        rpsActivePeriods.value = cur.filter((x) => x !== p)
    } else {
        rpsActivePeriods.value = ALL_RPS_PERIODS.filter((x) => x === p || cur.includes(x))
    }
    renderDlgRpsChart()
}

const setRpsThreshold = (m: number) => {
    rpsThreshold.value = m
    renderDlgRpsChart()
}

const initKlineChart = () => {
    if (!klineChartRef.value || klineData.value.length === 0) return
    if (klineChart) klineChart.dispose()
    if (rpsChart) {
        rpsChart.dispose()
        rpsChart = null
    }
    if (pbSubChart) {
        pbSubChart.dispose()
        pbSubChart = null
    }
    klineChart = echarts.init(klineChartRef.value as HTMLDivElement)
    klineChart.group = 'dlg-linked-group'

    const total = klineData.value.length
    const startIdx = Math.max(0, total - 252)
    const endIdx = Math.max(0, total - 1)

    const dates = klineData.value.map((d: any) => d.date)
    const ohlc = klineData.value.map((d: any) => [d.open, d.close, d.low, d.high])
    const volumes = klineData.value.map((d: any) => d.volume || 0)
    const colorUp = getCssVar('--danger-color')
    const colorDown = getCssVar('--success-color')
    const volumeColors = klineData.value.map((d: any) => d.close >= d.open ? colorUp : colorDown)

    const buyMarkers: any[] = []
    const sellMarkers: any[] = []
    for (const t of transactions.value) {
        const dateStr = t.date
        const idx = dates.indexOf(dateStr)
        if (idx === -1) continue
        const kd = klineData.value[idx]
        if (!kd) continue
        if (t.trans_type === 'BUY') {
            buyMarkers.push({ value: [dateStr, kd.low * 0.98], price: t.price, amount: t.amount })
        } else if (t.trans_type === 'SELL') {
            sellMarkers.push({ value: [dateStr, kd.high * 1.02], price: t.price, amount: t.amount })
        }
    }

    const cost = currentStock.value?.cost || summary.value?.avg_cost || summary.value?.cost_basis || 0
    const costColor = getCssVar('--warning-color')
    const costLine = cost > 0 ? [{
        yAxis: cost,
        lineStyle: { color: costColor, width: 1.5, type: 'dashed' },
        label: {
            formatter: `成本 ¥${cost.toFixed(2)}`,
            position: 'insideStartTop',
            color: costColor,
            fontSize: 11,
            fontWeight: 'bold',
            backgroundColor: 'rgba(0,0,0,0.55)',
            padding: [2, 6],
            borderRadius: 3
        }
    }] : []

    const series: any[] = [
        {
            type: 'candlestick', data: ohlc, xAxisIndex: 0, yAxisIndex: 0,
            itemStyle: { color: colorUp, color0: colorDown, borderColor: colorUp, borderColor0: colorDown },
            markLine: costLine.length > 0 ? { silent: true, symbol: 'none', data: costLine } : undefined
        },
        {
            type: 'bar', data: volumes.map((v: number, i: number) => ({
                value: v,
                itemStyle: { color: volumeColors[i], opacity: 0.5 }
            })),
            xAxisIndex: 1, yAxisIndex: 1,
        }
    ]

    if (buyMarkers.length > 0) {
        series.push({
            type: 'scatter', xAxisIndex: 0, yAxisIndex: 0,
            data: buyMarkers,
            symbol: 'triangle', symbolSize: 14,
            itemStyle: { color: colorUp },
            label: { show: true, formatter: 'B', position: 'bottom', color: colorUp, fontSize: 11, fontWeight: 'bold' },
            tooltip: { formatter: (p: any) => `<b>买入</b><br/>价格: ¥${p.data.price}<br/>数量: ${p.data.amount}` },
            z: 10
        })
    }

    if (sellMarkers.length > 0) {
        series.push({
            type: 'scatter', xAxisIndex: 0, yAxisIndex: 0,
            data: sellMarkers,
            symbol: 'triangle', symbolSize: 14, symbolRotate: 180,
            itemStyle: { color: colorDown },
            label: { show: true, formatter: 'S', position: 'top', color: colorDown, fontSize: 11, fontWeight: 'bold' },
            tooltip: { formatter: (p: any) => `<b>卖出</b><br/>价格: ¥${p.data.price}<br/>数量: ${p.data.amount}` },
            z: 10
        })
    }

    klineChart.setOption({
        tooltip: {
            trigger: 'axis',
            axisPointer: { type: 'cross' },
            formatter: (params: any) => {
                if (!params || !params.length) return ''
                const idx = params[0].dataIndex
                const row = klineData.value[idx]
                if (!row) return ''
                return (
                    `<b>${row.date}</b> <span style="opacity:0.65;font-size:11px">前复权</span>` +
                    `<br/>开盘: ${Number(row.open).toFixed(2)} &nbsp; 收盘: ${Number(row.close).toFixed(2)}` +
                    `<br/>最低: ${Number(row.low).toFixed(2)} &nbsp; 最高: ${Number(row.high).toFixed(2)}` +
                    `<br/>成交量: ${(Number(row.volume) || 0).toLocaleString()}`
                )
            }
        },
        grid: [
            { left: 60, right: 30, top: 12, height: '76%' },
            { left: 60, right: 30, top: '86%', height: '10%' }
        ],
        xAxis: [
            { type: 'category', data: dates, gridIndex: 0, axisLabel: { show: false } },
            { type: 'category', data: dates, gridIndex: 1, axisLabel: { show: false } }
        ],
        yAxis: [
            { type: 'value', gridIndex: 0, scale: true, splitArea: { show: true } },
            { type: 'value', gridIndex: 1, splitNumber: 2, axisLabel: { show: false } }
        ],
        dataZoom: [
            { type: 'inside', xAxisIndex: [0, 1], startValue: startIdx, endValue: endIdx },
        ],
        series
    })

    // 中图：RPS 强度曲线
    renderDlgRpsChart(startIdx, endIdx)

    // 下图：PB 估值走势 + 共享缩放滑块
    if (pbSubChartRef.value) {
        const valByDate = new Map<string, number | null>()
        for (const row of valuationData.value) {
            valByDate.set(row.date, row.pb != null ? Math.round(Number(row.pb) * 100) / 100 : null)
        }
        const pbSeries = dates.map((d: string) => valByDate.get(d) ?? null)
        const anchorPb = currentStock.value?.anchor_pb
        const anchorLine =
            anchorPb != null && Number(anchorPb) > 0
                ? [{
                    yAxis: Number(anchorPb),
                    lineStyle: { color: '#f59e0b', type: 'dashed', width: 1 },
                    label: { formatter: `行业PB锚 ${Number(anchorPb).toFixed(2)}`, position: 'insideEndTop', color: '#f59e0b', fontSize: 10 },
                }]
                : []
        pbSubChart = echarts.init(pbSubChartRef.value as HTMLDivElement)
        pbSubChart.group = 'dlg-linked-group'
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
            grid: { left: 60, right: 30, top: 16, bottom: 38 },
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
    }
    echarts.connect('dlg-linked-group')
}

const initValuationChart = () => {
    if (!valuationChartRef.value || valuationData.value.length === 0) return
    if (valuationChart) valuationChart.dispose()
    valuationChart = echarts.init(valuationChartRef.value as HTMLDivElement)

    const dates = valuationData.value.map((d: any) => d.date)
    const pbs = valuationData.value.map((d: any) => d.pb != null ? Math.round(d.pb * 100) / 100 : null)
    const pes = valuationData.value.map((d: any) => d.pe != null ? Math.round(d.pe * 100) / 100 : null)
    const closes = valuationData.value.map((d: any) => d.close != null ? Math.round(d.close * 100) / 100 : null)

    valuationChart.setOption({
        tooltip: { trigger: 'axis' },
        legend: { data: ['股价', 'PB', 'PE(TTM)'], top: 5 },
        grid: { left: 60, right: 60, bottom: 30, top: 40 },
        xAxis: { type: 'category', data: dates },
        yAxis: [
            { type: 'value', name: '股价', position: 'left' },
            { type: 'value', name: 'PB/PE', position: 'right' }
        ],
        series: [
            { name: '股价', type: 'line', data: closes, smooth: true, yAxisIndex: 0, lineStyle: { width: 2, color: getCssVar('--primary-color') } },
            { name: 'PB', type: 'line', data: pbs, smooth: true, yAxisIndex: 1, lineStyle: { width: 1.5, color: getCssVar('--warning-color') } },
            { name: 'PE(TTM)', type: 'line', data: pes, smooth: true, yAxisIndex: 1, lineStyle: { width: 1.5, color: getCssVar('--success-color'), type: 'dashed' } }
        ]
    })
}

// --- Resize logic ---
const startResize = (e: MouseEvent) => {
    e.preventDefault()
    e.stopPropagation()
    const dlg = (e.target as HTMLElement).closest('.el-dialog') as HTMLElement
    if (!dlg) return
    const startX = e.clientX
    const startY = e.clientY
    const startW = dlg.offsetWidth
    const startH = dlg.offsetHeight

    const onMouseMove = (ev: MouseEvent) => {
        const w = Math.max(600, startW + (ev.clientX - startX))
        const h = Math.max(400, startH + (ev.clientY - startY))
        dlg.style.width = w + 'px'
        dlg.style.height = h + 'px'
    }
    const onMouseUp = () => {
        document.removeEventListener('mousemove', onMouseMove)
        document.removeEventListener('mouseup', onMouseUp)
    }
    document.addEventListener('mousemove', onMouseMove)
    document.addEventListener('mouseup', onMouseUp)
}

const onClose = () => {
    stopAnalysis()
    aiResult.value = ''
    aiError.value = ''
    selectedStock.value = null
    clearData()
    emit('update:visible', false)
}
</script>

<style scoped>
.text-red { color: var(--danger-color); font-weight: bold; }
.text-green { color: var(--success-color); font-weight: bold; }
.detail-header { display: flex; gap: 16px; margin-bottom: 12px; }
.stat-card { flex: 1; background: var(--bg-secondary); border-radius: 8px; padding: 12px; text-align: center; }
.stat-label { font-size: 12px; color: var(--text-secondary); margin-bottom: 4px; }
.stat-value { font-size: 18px; font-weight: bold; }

/* Resizable dialog */
:deep(.stock-detail-dlg .el-dialog) {
    overflow: visible;
    min-width: 600px;
    max-height: 90vh;
}
:deep(.stock-detail-dlg .el-dialog__body) {
    max-height: 75vh;
    overflow-y: auto;
}
.trans-action-group {
    display: flex;
    gap: 4px;
    justify-content: center;
}
.trans-btn {
    padding: 2px 8px;
    border-radius: 5px;
    background: rgba(255, 255, 255, 0.06);
    border: 1px solid rgba(255, 255, 255, 0.10);
    color: var(--text-color);
    font-size: 11.5px;
    cursor: pointer;
    font-family: inherit;
    transition: all 0.12s;
    white-space: nowrap;
}
.trans-btn:hover { background: rgba(255, 255, 255, 0.12); }
.trans-btn--danger { color: var(--danger-color, #ff453a); border-color: rgba(255,69,58,0.20); }
.trans-btn--danger:hover { background: rgba(255,69,58,0.10); border-color: rgba(255,69,58,0.35); }
[data-theme="light"] .trans-btn { background: rgba(0,0,0,0.04); border-color: rgba(0,0,0,0.08); }
[data-theme="light"] .trans-btn:hover { background: rgba(0,0,0,0.08); }

.resize-grip {
    position: absolute;
    bottom: 4px;
    right: 8px;
    width: 20px;
    height: 20px;
    cursor: nwse-resize;
    font-size: 16px;
    color: var(--text-muted);
    user-select: none;
    line-height: 20px;
    text-align: center;
}
.resize-grip:hover {
    color: var(--primary-color);
}
.ai-result {
    white-space: pre-wrap;
    word-break: break-word;
    font-family: inherit;
    font-size: 13px;
    line-height: 1.7;
    color: var(--text-color);
    background: var(--bg-secondary, #f5f7fa);
    border-radius: 6px;
    padding: 10px 12px;
    margin: 0;
    max-height: 420px;
    overflow-y: auto;
}
.dlg-rps-toolbar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 6px 10px;
    padding: 6px 8px 2px;
    border-top: 1px dashed var(--border-color);
}
.dlg-rps-left {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 4px;
}
.dlg-rps-title { font-size: 11.5px; font-weight: 600; color: var(--text-secondary); margin-right: 4px; cursor: help; }
.dlg-rps-pill {
    border: 1px solid var(--border-color);
    background: transparent;
    color: var(--text-muted);
    font-size: 11px;
    font-weight: 600;
    padding: 1px 6px;
    border-radius: 4px;
    cursor: pointer;
    font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
}
.dlg-rps-pill.is-active { background: rgba(255, 255, 255, 0.08); }
.dlg-rps-pill--m.is-active {
    border-color: var(--danger-color, #ef4444);
    color: var(--danger-color, #ef4444);
    background: rgba(239, 68, 68, 0.12);
}
.dlg-rps-sep { width: 1px; height: 12px; background: var(--border-color); margin: 0 4px; }
.dlg-rps-m-lbl { font-size: 11px; color: var(--text-muted); }
.dlg-rps-latest {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    font-size: 11.5px;
    font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
    font-variant-numeric: tabular-nums;
    color: var(--text-secondary);
}
.dlg-rps-kv small { color: var(--text-muted); margin-right: 2px; }
.dlg-rps-kv.is-strong { color: var(--danger-color, #ef4444); font-weight: 700; }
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
</style>
