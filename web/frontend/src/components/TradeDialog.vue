<template>
    <el-dialog
        :model-value="visible"
        :title="dialogTitle"
        width="580px"
        :close-on-click-modal="!submitting"
        :close-on-press-escape="!submitting"
        :show-close="!submitting"
        @close="onClose"
    >
        <el-form label-width="80px">
            <!-- Stock selector: if stock prop provided, show disabled; else show search -->
            <el-form-item label="股票">
                <el-input v-if="props.stock" :model-value="`${props.stock.ts_code}  ${props.stock.name}`" disabled />
                <StockSearch
                    v-else
                    :mode="type === 'BUY' ? 'market' : 'holdings'"
                    :holdings-list="holdingsList"
                    v-model="selectedStock"
                    :placeholder="type === 'BUY' ? '搜索市场股票…' : '搜索持仓股票…'"
                />
            </el-form-item>
            <el-form-item v-if="isZeroAmountEquityEdit" label="入账金额">
                <div class="dividend-preview" style="width: 100%;">
                    <div class="est-row total">
                        <span>原导入净额（保持不变）:</span>
                        <span :class="type === 'DIVIDEND' ? 'text-green' : 'text-red'">
                            {{ type === 'DIVIDEND' ? '+' : '-' }}¥{{ Number(props.prefillForm?.total_amt || 0).toFixed(2) }}
                        </span>
                    </div>
                    <div style="color: var(--text-secondary); font-size: 12px; margin-top: 4px;">
                        券商流水导入的净额记录支持直接修改备注（如标注「股权登记日 YYYY-MM-DD」或 [CYCLE:CLOSED]/[CYCLE:ACTIVE]）以修正周期归属，原金额与现金保持不变。
                    </div>
                </div>
            </el-form-item>
            <el-form-item :label="priceLabel" v-if="!isZeroAmountEquityEdit && type !== 'SPLIT' && type !== 'DIVIDEND_TAX' && type !== 'TRANSFER_OUT'">
                <el-input-number v-model="form.price" :precision="type === 'DIVIDEND' ? 4 : 3" :step="type === 'DIVIDEND' ? 0.01 : 0.1" :min="0" style="width: 100%" />
            </el-form-item>
            <el-form-item label="扣税金额" v-if="!isZeroAmountEquityEdit && type === 'DIVIDEND_TAX'">
                <el-input-number v-model="form.price" :precision="2" :step="1" :min="0" style="width: 100%" />
                <div class="dividend-preview" style="margin-top: 8px;" v-if="form.price > 0">
                    <div class="est-row"><span>扣税金额:</span><span class="text-red">-¥{{ form.price.toFixed(2) }}</span></div>
                    <div class="est-row total"><span>成本增加:</span><span class="text-red">+¥{{ form.price.toFixed(2) }}</span></div>
                    <div style="color: var(--text-secondary); font-size: 12px; margin-top: 4px;">股息红利差异扣税记为支出，增加持仓成本</div>
                </div>
            </el-form-item>
            <el-form-item :label="amountLabel" v-if="!isZeroAmountEquityEdit && type !== 'DIVIDEND_TAX'">
                <div style="display: flex; align-items: center; gap: 8px; width: 100%;">
                    <el-input-number
                        v-model="form.amount"
                        :step="100"
                        :min="type === 'SPLIT' ? -1000000000 : 0"
                        :max="(type === 'SELL' || type === 'TRANSFER_OUT') ? Math.max((currentStock?.quantity || 0) + (props.editTransactionId != null ? Math.abs(props.prefillForm?.amount || 0) : 0), 99999) : 1000000000"
                        style="flex: 1"
                    />
                    <span v-if="sellExceedsHolding" class="exceed-warning">超过持仓数，请修改</span>
                </div>
                <!-- Sell Quick Buttons -->
                <div v-if="type === 'SELL'" class="quick-buttons">
                    <el-button size="small" @click="setSellRatio(0.25)">1/4仓</el-button>
                    <el-button size="small" @click="setSellRatio(1/3)">1/3仓</el-button>
                    <el-button size="small" @click="setSellRatio(0.5)">1/2仓</el-button>
                    <el-button size="small" type="warning" @click="setSellRatio(1)">全仓</el-button>
                </div>
                <!-- SPLIT Info -->
                <div v-if="type === 'SPLIT'" class="split-info">
                    <el-text type="info">正数为送股/拆股，负数为合股/缩股（例如 10 送 2 填 200，合股减少填 -50）</el-text>
                </div>
            </el-form-item>
            <el-form-item label="成交日期" v-if="type !== 'SPLIT'">
                <el-date-picker v-model="form.date" value-format="YYYY-MM-DD" :disabled="isZeroAmountEquityEdit" style="width: 100%" />
            </el-form-item>
            <el-form-item label="登记日期" v-if="type === 'SPLIT'">
                <el-date-picker v-model="form.date" value-format="YYYY-MM-DD" style="width: 100%" />
            </el-form-item>
            <el-form-item label="备注">
                <el-input v-model="form.remarks" />
            </el-form-item>
            <!-- Trade Estimate -->
            <el-form-item label="交易明细" v-if="type === 'BUY' || type === 'SELL'">
                <div class="trade-estimate">
                    <div class="est-row">
                        <span>成交金额{{ isCurrentHkdCounter ? ' (原币 HKD)' : '' }}:</span>
                        <span>{{ isCurrentHkdCounter ? 'HK$' : '¥' }}{{ (form.price * form.amount).toLocaleString() }}</span>
                    </div>
                    <div v-if="isCurrentHkdCounter" style="color: var(--text-secondary); font-size: 12px; margin: 2px 0 4px;">
                        港股港币柜台成交（参考汇率 {{ effectiveFxRate.toFixed(4) }}），以下费用与总额已折算人民币（CNY）预估
                    </div>
                    <div class="est-row">
                        <span>预估费用<template v-if="feeEstimate.transferFee > 0">（含过户费 ¥{{ feeEstimate.transferFee.toFixed(2) }}）</template><template v-else-if="feeEstimate.exemptStampAndTransfer">（免过户费）</template>:</span>
                        <span>¥{{ estimatedFee.toFixed(2) }}</span>
                    </div>
                    <div v-if="brokerRatesLoading" style="color: var(--text-secondary); font-size: 11.5px; margin-bottom: 4px;">
                        正在加载账户券商费率…
                    </div>
                    <div v-else-if="brokerRatesFailed" style="color: var(--warning-color); font-size: 11.5px; margin-bottom: 4px;">
                        券商费率读取失败，当前按默认费率预估（实际记账以服务端券商配置为准）
                    </div>
                    <div class="est-row" v-if="type === 'SELL'">
                        <span>印花税<template v-if="feeEstimate.exemptStampAndTransfer">（免征）</template>:</span>
                        <span>¥{{ estimatedStampTax.toFixed(2) }}</span>
                    </div>
                    <div class="est-row total">
                        <span>预估总额 (CNY):</span>
                        <span :class="type === 'BUY' ? 'text-green' : 'text-red'">
                            ¥{{ estimatedTotal.toFixed(2) }}
                        </span>
                    </div>
                    <div style="color: var(--text-secondary); font-size: 11.5px; margin-top: 6px;">
                        以上佣金/印花税按券商费率暂估（标「估」），后续导入券商流水将自动核销替换
                    </div>
                </div>
            </el-form-item>
            <!-- SPLIT Preview -->
            <el-form-item label="执行预览" v-if="type === 'SPLIT' && form.amount > 0">
                <div class="split-preview">
                    <div>原持仓: {{ currentStock?.quantity || 0 }} 股</div>
                    <div>送股后: {{ (currentStock?.quantity || 0) + form.amount }} 股</div>
                    <div>成本不变，单位成本将摊薄</div>
                </div>
            </el-form-item>
            <!-- RIGHTS Preview -->
            <el-form-item label="配股明细" v-if="type === 'RIGHTS' && form.amount > 0">
                <div class="rights-preview">
                    <div class="est-row"><span>配股价格:</span><span>¥{{ form.price }}</span></div>
                    <div class="est-row"><span>配股数量:</span><span>{{ form.amount }} 股</span></div>
                    <div class="est-row"><span>手续费:</span><span class="text-green">¥0（配股免佣金）</span></div>
                    <div class="est-row total"><span>应付金额:</span><span>¥{{ (form.price * form.amount).toLocaleString() }}</span></div>
                    <div style="margin-top: 8px; color: var(--text-secondary); font-size: 12px;">
                        配股后持仓: {{ (currentStock?.quantity || 0) + form.amount }} 股
                    </div>
                </div>
            </el-form-item>
            <!-- DIVIDEND Preview -->
            <el-form-item label="分红明细" v-if="type === 'DIVIDEND' && form.price > 0">
                <div class="dividend-preview">
                    <div class="est-row"><span>每股分红:</span><span>¥{{ form.price }}</span></div>
                    <div class="est-row"><span>分红股数:</span><span>{{ form.amount }} 股</span></div>
                    <div class="est-row"><span>手续费:</span><span class="text-green">¥0（分红无手续费）</span></div>
                    <div class="est-row total"><span>分红金额:</span><span class="text-green">+¥{{ (form.price * form.amount).toFixed(2) }}</span></div>
                    <div style="margin-top: 12px; padding-top: 8px; border-top: 1px dashed var(--border-color);">
                        <div class="est-row"><span>成本冲减:</span><span class="text-green">-¥{{ (form.price * form.amount).toFixed(2) }}</span></div>
                        <div style="color: var(--text-secondary); font-size: 12px; margin-top: 4px;">按同花顺方式：分红冲减持仓成本</div>
                    </div>
                </div>
            </el-form-item>
            <!-- Position Impact Preview -->
            <el-form-item label="执行后影响" v-if="form.amount > 0 && (type === 'BUY' || type === 'SELL')">
                <div class="impact-preview">
                    <div class="impact-row">
                        <span>总仓位:</span>
                        <span>{{ currentPositionRatio.toFixed(2) }}% → </span>
                        <span :class="newPositionClass">{{ newPositionRatio.toFixed(2) }}%</span>
                        <span v-if="positionWarning" class="warning-text">({{ positionWarning }})</span>
                    </div>
                </div>
            </el-form-item>
        </el-form>
        <template #footer>
            <el-button @click="onClose" :disabled="submitting">取消</el-button>
            <el-button
                :type="confirmButtonType"
                @click="handleSubmit"
                :loading="submitting"
                :disabled="submitting || sellExceedsHolding || !currentStock"
            >
                确认{{ confirmLabel }}
            </el-button>
        </template>
    </el-dialog>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import api, { userMessage } from '../api'
import { ElMessage } from 'element-plus'
import { useAccountStore } from '../stores/account'
import { storeToRefs } from 'pinia'
import StockSearch from './StockSearch.vue'
import { getShanghaiDateString } from '../utils/date'
import { confirmDuplicateTransaction } from '../utils/duplicateConfirm'
import {
    type BrokerRateConfig,
    DEFAULT_BROKER_RATES,
    normalizeBrokerRates,
    estimateTradeFees,
} from '../utils/tradeFees'

const props = withDefaults(defineProps<{
    visible: boolean
    stock?: any
    type: 'BUY' | 'SELL' | 'SPLIT' | 'RIGHTS' | 'DIVIDEND' | 'DIVIDEND_TAX' | 'TRANSFER_OUT'
    analysisData?: any
    holdingsList?: any[]
    prefillForm?: { price: number; amount: number; date: string; remarks: string; price_currency?: string; fx_rate?: number; total_amt?: number }
    // 非空时进入「原子修改」模式：提交走 PUT /api/transactions/{id}，不再先删后补录
    editTransactionId?: number | null
}>(), {
    editTransactionId: null,
})

const isZeroAmountEquityEdit = computed(() =>
    props.editTransactionId != null
    && (props.type === 'DIVIDEND' || props.type === 'DIVIDEND_TAX')
    && Number(props.prefillForm?.amount ?? 1) === 0
)

const emit = defineEmits<{
    (e: 'update:visible', val: boolean): void
    (e: 'success', payload?: { ts_code: string; name: string; type: string; transaction_id?: number; account_id?: string }): void
}>()

const store = useAccountStore()
const { currentAccountId, currentAccount } = storeToRefs(store)

const selectedStock = ref<any>(null)
const currentStock = computed(() => selectedStock.value || props.stock || null)

const form = ref({
    price: 0,
    amount: 0,
    date: getShanghaiDateString(),
    remarks: ''
})

// ── Broker Rates ──
const brokerRates = ref<BrokerRateConfig>({ ...DEFAULT_BROKER_RATES })
const brokerRatesLoading = ref(false)
const brokerRatesFailed = ref(false)
const brokerRatesBoundKey = ref('')
let brokerRateReqSeq = 0

const fetchBrokerRates = async () => {
    const seq = ++brokerRateReqSeq
    const accId = currentAccountId.value
    const brokerId = currentAccount.value?.broker_id
    const bindKey = `${accId || ''}:${brokerId || ''}`
    // 切换账户或券商时立即作废旧费率快照，避免在新券商加载中或失败后沿用上一账户费率
    brokerRates.value = { ...DEFAULT_BROKER_RATES }
    brokerRatesFailed.value = false
    brokerRatesBoundKey.value = bindKey
    if (!brokerId) {
        brokerRatesLoading.value = false
        return
    }
    brokerRatesLoading.value = true
    try {
        const res = await api.get('/api/brokers')
        if (seq !== brokerRateReqSeq || accId !== currentAccountId.value || brokerId !== currentAccount.value?.broker_id) {
            return
        }
        if (res.data?.status === 'success' && Array.isArray(res.data.data)) {
            const broker = res.data.data.find((b: any) => b.id === brokerId)
            brokerRates.value = normalizeBrokerRates(broker)
            brokerRatesBoundKey.value = bindKey
        } else {
            brokerRatesFailed.value = true
        }
    } catch {
        if (seq === brokerRateReqSeq && accId === currentAccountId.value && brokerId === currentAccount.value?.broker_id) {
            brokerRates.value = { ...DEFAULT_BROKER_RATES }
            brokerRatesFailed.value = true
        }
    } finally {
        if (seq === brokerRateReqSeq) {
            brokerRatesLoading.value = false
        }
    }
}

watch(
    () => [props.visible, currentAccountId.value, currentAccount.value?.broker_id] as const,
    ([vis]) => {
        if (vis && !['SPLIT', 'RIGHTS', 'DIVIDEND', 'DIVIDEND_TAX', 'TRANSFER_OUT'].includes(props.type)) {
            fetchBrokerRates()
        }
    }
)

const initFormFromStock = async (stock: any, type: string) => {
    form.value = {
        price: (type === 'SPLIT' || type === 'TRANSFER_OUT') ? 0 : (type === 'DIVIDEND' || type === 'DIVIDEND_TAX' ? 0 : (stock?.price || 0)),
        amount: type === 'DIVIDEND' ? (stock?.quantity || 0) : (type === 'DIVIDEND_TAX' ? 1 : 0),
        date: getShanghaiDateString(),
        remarks: type === 'SPLIT' ? '送股/拆股' : (type === 'RIGHTS' ? '配股' : (type === 'DIVIDEND' ? '现金分红' : (type === 'DIVIDEND_TAX' ? '股息红利差异扣税' : (type === 'TRANSFER_OUT' ? '股份转出' : ''))))
    }
    if (!['SPLIT', 'RIGHTS', 'DIVIDEND', 'DIVIDEND_TAX', 'TRANSFER_OUT'].includes(type)) {
        await fetchBrokerRates()
    }
}

let currentClientRequestId = ''
let currentClientIntentKey = ''
function newTradeClientRequestId(): string {
    return `td-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

// ── Init form when dialog opens ──
watch(() => props.visible, async (val) => {
    if (val) {
        currentClientRequestId = newTradeClientRequestId()
    }
    if (val && props.stock) {
        await initFormFromStock(props.stock, props.type)
        // Overlay with prefill values if provided (re-record mode)
        if (props.prefillForm) {
            form.value = { ...form.value, ...props.prefillForm }
        }
    }
    if (!val) {
        selectedStock.value = null
    }
})

watch(
    () => [currentStock.value?.ts_code, props.type, form.value.price, form.value.amount, form.value.date, form.value.remarks],
    () => {
        if (!submitting.value) {
            currentClientRequestId = newTradeClientRequestId()
        }
    }
)

// When user selects a stock in the dialog (no props.stock)
watch(selectedStock, async (stock) => {
    if (stock) {
        await initFormFromStock(stock, props.type)
    }
})

const onClose = () => {
    if (submitting.value) return
    selectedStock.value = null
    emit('update:visible', false)
}

// ── Computed Labels ──
const dialogTitle = computed(() => {
    const labels: Record<string, string> = { BUY: '买入', SELL: '卖出', SPLIT: '送股/拆股', RIGHTS: '配股', DIVIDEND: '现金分红', DIVIDEND_TAX: '股息红利差异扣税', TRANSFER_OUT: '股份转出' }
    const stockName = currentStock.value?.name || ''
    const prefix = props.editTransactionId != null ? '修改' : ''
    return `${prefix}${labels[props.type] || props.type}${stockName ? ' - ' + stockName : ''}`
})

const priceLabel = computed(() => {
    if (props.type === 'RIGHTS') return '配股价格'
    if (props.type === 'DIVIDEND') return '每股分红'
    return '成交价格'
})

const amountLabel = computed(() => {
    const labels: Record<string, string> = { SPLIT: '送股数量', RIGHTS: '配股数量', DIVIDEND: '分红股数', TRANSFER_OUT: '转出数量', BUY: '成交数量', SELL: '成交数量' }
    return labels[props.type] || '成交数量'
})

const confirmLabel = computed(() => {
    const labels: Record<string, string> = { BUY: '买入', SELL: '卖出', SPLIT: '送股', RIGHTS: '配股', DIVIDEND: '分红', DIVIDEND_TAX: '扣税', TRANSFER_OUT: '转出' }
    return labels[props.type] || ''
})

const confirmButtonType = computed(() => {
    const types: Record<string, string> = { BUY: 'success', SELL: 'warning', DIVIDEND: 'danger', SPLIT: 'primary', RIGHTS: 'primary', DIVIDEND_TAX: 'warning', TRANSFER_OUT: 'info' }
    return types[props.type] || 'primary'
})

const isCurrentHkdCounter = computed(() => {
    const prefillCurr = String((props.prefillForm as any)?.price_currency || '').toUpperCase().trim()
    if (prefillCurr === 'CNY') return false
    if (prefillCurr === 'HKD') return true
    const code = String(currentStock.value?.ts_code || '').toUpperCase().trim()
    return code.endsWith('.HK') && !/^8\d{4}\.HK$/.test(code)
})

const fetchedFxRate = ref<{ date: string; rate: number } | null>(null)
let fxFetchToken = 0
const fetchTradeFxRate = async (tradeDate?: string) => {
    const token = ++fxFetchToken
    const reqDate = tradeDate || ''
    if (!isCurrentHkdCounter.value) {
        fetchedFxRate.value = null
        return
    }
    try {
        const res = await api.get('/api/fx-rate', { params: reqDate ? { trade_date: reqDate } : {} })
        if (token !== fxFetchToken || (form.value.date || '') !== reqDate) return
        const r = Number(res.data?.rate)
        if (Number.isFinite(r) && r > 0.5 && r < 2.0) {
            fetchedFxRate.value = { date: reqDate, rate: r }
        }
    } catch { /* fallback 0.92 */ }
}

const effectiveFxRate = computed(() => {
    if (!isCurrentHkdCounter.value) return 1.0
    const prefillFx = Number((props.prefillForm as any)?.fx_rate)
    if (Number.isFinite(prefillFx) && prefillFx > 0.5 && prefillFx < 2.0) return prefillFx
    const curDate = form.value.date || ''
    if (fetchedFxRate.value && fetchedFxRate.value.date === curDate) return fetchedFxRate.value.rate
    return 0.92
})

watch(() => [props.visible, currentStock.value?.ts_code, form.value.date], ([vis]) => {
    if (vis && isCurrentHkdCounter.value && !(props.prefillForm as any)?.fx_rate) {
        fetchTradeFxRate(form.value.date)
    }
}, { immediate: true })

// ── Fee Calculations (统一复用后端口径：含过户费、合法 0 费率、ETF/可转债免税及港股汇率) ──
const feeEstimate = computed(() =>
    estimateTradeFees({
        tsCode: currentStock.value?.ts_code || '',
        transType: props.type,
        price: form.value.price,
        amount: form.value.amount,
        fxRate: effectiveFxRate.value,
        rates: brokerRates.value,
    })
)
const estimatedFee = computed(() => feeEstimate.value.fee)
const estimatedStampTax = computed(() => feeEstimate.value.stampTax)
const estimatedTotal = computed(() => feeEstimate.value.netTotal)

// ── Sell Validation ──
// 修改模式下原卖出记录尚未删除、其股数已被现持仓扣除，需加回预填数量作为上限
const sellExceedsHolding = computed(() => {
    if (props.type !== 'SELL' && props.type !== 'TRANSFER_OUT') return false
    const ceiling = (currentStock.value?.quantity || 0)
        + (props.editTransactionId != null ? Math.abs(props.prefillForm?.amount || 0) : 0)
    return form.value.amount > ceiling
})

const setSellRatio = (ratio: number) => {
    const holding = currentStock.value?.quantity || 0
    if (ratio >= 1) { form.value.amount = holding; return }
    const lots = Math.floor(holding * ratio / 100) * 100
    form.value.amount = lots > 0 ? lots : Math.min(holding, 100)
}

// ── Position Impact ──
const totalMarketValue = computed(() => {
    if (!props.analysisData?.holdings) return 0
    return props.analysisData.holdings.reduce((sum: number, h: any) => sum + (h.market_value || 0), 0)
})

const totalAssets = computed(() => totalMarketValue.value + (currentAccount.value?.cash_balance || 0))
const currentPositionRatio = computed(() => totalAssets.value === 0 ? 0 : (totalMarketValue.value / totalAssets.value) * 100)

const newPositionRatio = computed(() => {
    if (totalAssets.value === 0) return 0
    const tv = form.value.price * form.value.amount * effectiveFxRate.value
    let newMV = totalMarketValue.value
    let newTotal = totalAssets.value
    if (props.type === 'BUY') { newMV += tv; newTotal = newMV + (currentAccount.value?.cash_balance || 0) - tv - estimatedFee.value }
    else { newMV -= tv; newTotal = newMV + (currentAccount.value?.cash_balance || 0) + tv - estimatedFee.value - estimatedStampTax.value }
    return newTotal > 0 ? (newMV / newTotal) * 100 : 0
})

const newPositionClass = computed(() => {
    if (newPositionRatio.value > 60) return 'text-red'
    if (newPositionRatio.value < 40) return 'text-green'
    return 'text-normal'
})

const positionWarning = computed(() => newPositionRatio.value > 60 ? '超过目标仓位' : '')

const TRADE_UNKNOWN_KEY_PREFIX = 'invest-trade-idem-v1:'
function tradeIntentKey(accountId: string, code: string, type: string, price: number, amount: number, date: string): string {
    const amtKey = type === 'SPLIT' ? Math.trunc(amount) : Math.abs(amount)
    return `${TRADE_UNKNOWN_KEY_PREFIX}${accountId}|${code}|${type}|${Number(price).toFixed(4)}|${amtKey}|${date}`
}

// ── Submit ──
const submitting = ref(false)
const handleSubmit = async () => {
    if (submitting.value) return
    if (!currentAccountId.value || !currentStock.value) return
    submitting.value = true
    const accId = currentAccountId.value
    const tsCode = String(currentStock.value.ts_code || '').toUpperCase().trim()
    const amount = props.type === 'SELL'
        ? -Math.abs(form.value.amount)
        : (props.type === 'SPLIT' ? Math.trunc(form.value.amount) : Math.abs(form.value.amount))
    const isHkdCounter = tsCode.endsWith('.HK') && !/^8\d{4}\.HK$/.test(tsCode)
    const intentKey = tradeIntentKey(accId, tsCode, props.type, form.value.price, amount, form.value.date)
    let usedReqId = ''
    const applySuccess = (res: any) => {
        if (props.editTransactionId == null) {
            try { sessionStorage.removeItem(intentKey) } catch { /* ignore */ }
            currentClientRequestId = ''
            currentClientIntentKey = ''
        }
        if (res.data.holdings_rebuilt === false && res.data.warning) {
            ElMessage.warning({
                message: `交易已保存（资金变动: ¥${res.data.cash_change}），但持仓未重算：${res.data.warning}`,
                duration: 0,
                showClose: true,
            })
        } else if (res.data.warning) {
            ElMessage.warning(`交易已保存（资金变动: ¥${res.data.cash_change}）：${res.data.warning}`)
        } else {
            ElMessage.success(`交易成功! 资金变动: ¥${res.data.cash_change}`)
        }
        emit('update:visible', false)
        emit('success', {
            ts_code: currentStock.value.ts_code,
            name: currentStock.value.name,
            type: props.type,
            transaction_id: res.data.id ?? props.editTransactionId ?? undefined,
            account_id: accId,
        })
    }
    const basePayload: Record<string, unknown> = {
        ts_code: tsCode,
        name: currentStock.value.name,
        trans_type: props.type,
        price: props.type === 'TRANSFER_OUT' ? 0 : form.value.price,
        amount,
        date: form.value.date,
        remarks: form.value.remarks,
    }
    if (props.editTransactionId == null && isHkdCounter && ['BUY', 'SELL', 'RIGHTS'].includes(props.type)) {
        basePayload.price_currency = 'HKD'
    }
    // 新建买入时携带买入时点 PB，供卖出分桶使用（修改模式沿用后端已有快照）
    if (props.type === 'BUY' && props.editTransactionId == null && (currentStock.value as any)?.pb > 0) {
        basePayload.buy_pb = (currentStock.value as any).pb
    }
    try {
        const payload: Record<string, unknown> = { ...basePayload }
        // 新建交易携带单次提交幂等键：若上次同内容请求超时结果未知，跨重开自动复用同一幂等键；
        // 若用户在超时后修改了内容（如 +50 改为 -50），必须为新 intentKey 生成全新幂等键，避免复用旧键触发 409
        if (props.editTransactionId == null) {
            let stored = ''
            try {
                stored = sessionStorage.getItem(intentKey) || ''
            } catch { /* ignore */ }
            if (stored) {
                currentClientRequestId = stored
                currentClientIntentKey = intentKey
            } else if (!currentClientRequestId || currentClientIntentKey !== intentKey) {
                currentClientRequestId = newTradeClientRequestId()
                currentClientIntentKey = intentKey
            }
            usedReqId = currentClientRequestId
            payload.client_request_id = usedReqId
            // 发送前即持久化幂等键：即便请求在途时刷新页面，重录同一笔仍复用同一幂等键
            try { sessionStorage.setItem(intentKey, usedReqId) } catch { /* ignore */ }
        }
        const res = props.editTransactionId != null
            ? await api.put(`/api/transactions/${props.editTransactionId}`, payload)
            : await api.post(`/api/transactions/${encodeURIComponent(accId)}`, payload)
        if (res.data.status === 'success') {
            applySuccess(res)
        }
    } catch (e: any) {
        const status = e?.response?.status
        const detail = e?.response?.data?.detail
        if (
            props.editTransactionId == null
            && status === 409
            && detail?.code === 'DUPLICATE_TRANSACTION'
        ) {
            try { sessionStorage.removeItem(intentKey) } catch { /* ignore */ }
            const confirmed = await confirmDuplicateTransaction(detail)
            if (!confirmed) {
                return
            }
            const freshReqId = newTradeClientRequestId()
            currentClientRequestId = freshReqId
            currentClientIntentKey = intentKey
            try { sessionStorage.setItem(intentKey, freshReqId) } catch { /* ignore */ }
            try {
                const retryRes = await api.post(`/api/transactions/${encodeURIComponent(accId)}`, {
                    ...basePayload,
                    allow_duplicate: true,
                    client_request_id: freshReqId,
                })
                if (retryRes.data.status === 'success') {
                    applySuccess(retryRes)
                }
                return
            } catch (retryErr: any) {
                ElMessage.error(userMessage(retryErr, '交易失败'))
                return
            }
        }
        if (props.editTransactionId == null && usedReqId) {
            if (!status || status >= 500) {
                try { sessionStorage.setItem(intentKey, usedReqId) } catch { /* ignore */ }
            } else if (status >= 400 && status < 500 && status !== 409) {
                try { sessionStorage.removeItem(intentKey) } catch { /* ignore */ }
            }
        }
        ElMessage.error(userMessage(e, '交易失败'))
    } finally {
        submitting.value = false
    }
}
</script>

<style scoped>
.text-red { color: var(--danger-color); font-weight: bold; }
.text-green { color: var(--success-color); font-weight: bold; }
.text-normal { color: var(--text-color); }
.exceed-warning { color: var(--danger-color); font-size: 12px; white-space: nowrap; }
.warning-text { color: var(--warning-color); font-size: 12px; margin-left: 8px; }
.quick-buttons { margin-top: 8px; display: flex; gap: 6px; }
.split-info { margin-top: 8px; }
.trade-estimate, .split-preview, .rights-preview, .dividend-preview { background: var(--bg-secondary); border-radius: 8px; padding: 12px; }
.est-row { display: flex; justify-content: space-between; padding: 4px 0; }
.est-row.total { border-top: 1px solid var(--border-color); margin-top: 8px; padding-top: 8px; font-weight: bold; }
.impact-preview { background: var(--bg-secondary); border-radius: 8px; padding: 12px; }
.impact-row { display: flex; gap: 8px; align-items: center; padding: 4px 0; }
</style>
