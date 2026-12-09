<template>
    <el-dialog
        :model-value="visible"
        title="新增股票买入"
        width="580px"
        :close-on-click-modal="!submitting"
        :close-on-press-escape="!submitting"
        :show-close="!submitting"
        @close="handleClose"
    >
        <el-form label-width="80px">
            <el-form-item label="股票代码">
                <div style="display: flex; gap: 10px;">
                    <el-autocomplete
                        v-model="form.ts_code" 
                        :fetch-suggestions="querySearchAsync"
                        :trigger-on-focus="false"
                        placeholder="输入代码或名称搜索 (如 600519)" 
                        style="flex: 1"
                        @select="handleSelectStock"
                    >
                        <template #default="{ item }">
                            <span style="float: left">{{ item.value }}</span>
                            <span style="float: right; color: var(--text-secondary); font-size: 13px; margin-left: 10px;">{{ item.name }}</span>
                        </template>
                    </el-autocomplete>
                    <el-button @click="lookupStockName" :loading="lookingUp">查询</el-button>
                </div>
            </el-form-item>
            <el-form-item label="股票名称">
                <el-input v-model="form.name" placeholder="输入代码后自动查询" />
            </el-form-item>
            <el-form-item label="买入价格">
                <el-input-number v-model="form.price" :precision="2" :step="0.1" :min="0" style="width: 100%" />
            </el-form-item>
            <el-form-item label="买入数量">
                <el-input-number v-model="form.amount" :step="100" :min="0" style="width: 100%" />
            </el-form-item>
            <el-form-item label="买入日期">
                <el-date-picker v-model="form.date" value-format="YYYY-MM-DD" style="width: 100%" />
            </el-form-item>
            <el-form-item label="备注">
                <el-input v-model="form.remarks" placeholder="可选" />
            </el-form-item>
            <el-form-item label="交易预览" v-if="form.price > 0 && form.amount > 0">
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
                        <span>¥{{ feeEstimate.fee.toFixed(2) }}</span>
                    </div>
                    <div v-if="brokerRatesLoading" style="color: var(--text-secondary); font-size: 11.5px; margin-bottom: 4px;">
                        正在加载账户券商费率…
                    </div>
                    <div v-else-if="brokerRatesFailed" style="color: var(--warning-color); font-size: 11.5px; margin-bottom: 4px;">
                        券商费率读取失败，当前按默认费率预估（实际记账以服务端券商配置为准）
                    </div>
                    <div class="est-row total"><span>预估总额 (CNY):</span><span class="text-green">¥{{ feeEstimate.netTotal.toFixed(2) }}</span></div>
                </div>
            </el-form-item>
        </el-form>
        <template #footer>
            <el-button @click="handleClose" :disabled="submitting">取消</el-button>
            <el-button 
                type="success" 
                @click="handleSubmit"
                :loading="submitting"
                :disabled="submitting || lookingUp || !form.ts_code || !form.name || form.amount <= 0"
            >
                确认买入
            </el-button>
        </template>
    </el-dialog>
</template>

<script setup lang="ts">
import { ref, computed, watch } from 'vue'
import api from '../api'
import { ElMessage } from 'element-plus'
import { useAccountStore } from '../stores/account'
import { storeToRefs } from 'pinia'
import { getShanghaiDateString } from '../utils/date'
import {
    type BrokerRateConfig,
    DEFAULT_BROKER_RATES,
    normalizeBrokerRates,
    estimateTradeFees,
} from '../utils/tradeFees'

const props = defineProps<{ visible: boolean }>()
const emit = defineEmits(['update:visible', 'success'])

const store = useAccountStore()
const { currentAccountId, currentAccount } = storeToRefs(store)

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

const lookingUp = ref(false)
const submitting = ref(false)
let lookupSeq = 0
let dialogSession = 0
let lastFilledCode = ''
let currentClientRequestId = ''
const form = ref({
    ts_code: '',
    name: '',
    price: 0,
    amount: 0,
    date: getShanghaiDateString(),
    remarks: ''
})

function newClientRequestId(): string {
    return `nb-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

function normalizeTsCode(raw: string): string {
    let code = String(raw || '').toUpperCase().trim()
    if (code && !code.includes('.')) {
        if (code.startsWith('6')) code += '.SH'
        else if (code.startsWith('0') || code.startsWith('3')) code += '.SZ'
    }
    return code
}

const handleClose = () => {
    if (submitting.value) return
    emit('update:visible', false)
}

watch(() => props.visible, (val) => {
    dialogSession++
    lookupSeq++
    lookingUp.value = false
    lastFilledCode = ''
    if (val) {
        currentClientRequestId = newClientRequestId()
        form.value = { ts_code: '', name: '', price: 0, amount: 0, date: getShanghaiDateString(), remarks: '' }
    }
})

watch(
    () => [props.visible, currentAccountId.value, currentAccount.value?.broker_id] as const,
    ([vis]) => {
        if (vis) fetchBrokerRates()
    },
    { immediate: true }
)

watch(
    () => [form.value.ts_code, form.value.price, form.value.amount, form.value.date, form.value.remarks],
    () => {
        if (!submitting.value) {
            currentClientRequestId = newClientRequestId()
        }
    }
)

watch(() => form.value.ts_code, (val) => {
    const normalized = normalizeTsCode(val)
    if (normalized !== lastFilledCode) {
        // 任何代码变更都立即作废在途查询；若此前存在自动填入快照则同步清空，避免串股提交
        lookupSeq++
        lookingUp.value = false
        if (lastFilledCode) {
            form.value.name = ''
            form.value.price = 0
            lastFilledCode = ''
        }
    }
})

const isCurrentHkdCounter = computed(() => {
    const code = normalizeTsCode(form.value.ts_code)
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
        if (token !== fxFetchToken || (form.value.date || '') !== reqDate || !isCurrentHkdCounter.value) return
        const r = Number(res.data?.rate)
        if (Number.isFinite(r) && r > 0.5 && r < 2.0) {
            fetchedFxRate.value = { date: reqDate, rate: r }
        }
    } catch { /* fallback 0.92 */ }
}

const effectiveFxRate = computed(() => {
    if (!isCurrentHkdCounter.value) return 1.0
    const curDate = form.value.date || ''
    if (fetchedFxRate.value && fetchedFxRate.value.date === curDate) return fetchedFxRate.value.rate
    return 0.92
})

watch(() => [props.visible, isCurrentHkdCounter.value, form.value.date] as const, ([vis, hkd]) => {
    if (vis && hkd) {
        fetchTradeFxRate(form.value.date)
    } else if (!hkd) {
        fxFetchToken++
        fetchedFxRate.value = null
    }
})

const feeEstimate = computed(() =>
    estimateTradeFees({
        tsCode: normalizeTsCode(form.value.ts_code),
        transType: 'BUY',
        price: form.value.price,
        amount: form.value.amount,
        fxRate: effectiveFxRate.value,
        rates: brokerRates.value,
    })
)

const querySearchAsync = (queryString: string, cb: (arg: any) => void) => {
    if (!queryString) { cb([]); return }
    api.get('/api/market/search', { params: { q: queryString } })
        .then(res => cb(res.data.status === 'success' ? res.data.data : []))
        .catch(() => cb([]))
}

const handleSelectStock = (item: any) => {
    const code = normalizeTsCode(item.ts_code)
    lastFilledCode = code
    form.value.ts_code = code
    form.value.name = item.name || ''
    form.value.price = 0
    lookupStockName()
}

const lookupStockName = async () => {
    const code = normalizeTsCode(form.value.ts_code)
    if (!code) return
    const seq = ++lookupSeq
    const session = dialogSession
    lookingUp.value = true
    form.value.ts_code = code
    lastFilledCode = code
    try {
        const res = await api.get(`/api/stocks/info/${encodeURIComponent(code)}`)
        if (seq !== lookupSeq || session !== dialogSession || !props.visible || normalizeTsCode(form.value.ts_code) !== code) {
            return
        }
        if (res.data.status === 'success' && res.data.data) {
            // 绑定后端返回的规范 ts_code（例如北交所 .BJ 自动补全），与名称/价格形成同一快照
            const canonicalCode = String(res.data.data.ts_code || code).toUpperCase().trim()
            lastFilledCode = canonicalCode
            form.value.ts_code = canonicalCode
            form.value.name = res.data.data.name || ''
            if (res.data.data.price) form.value.price = res.data.data.price
        } else {
            ElMessage.warning(`未找到该股票: ${res.data.message || '数据异常'}`)
        }
    } catch {
        if (seq === lookupSeq && session === dialogSession && props.visible) {
            ElMessage.warning('查询失败，请手动输入股票名称')
        }
    } finally {
        if (seq === lookupSeq) {
            lookingUp.value = false
        }
    }
}

const CANONICAL_TS_CODE_RE = /^(?:\d{6}\.(?:SH|SZ|BJ|NQ)|\d{5}\.HK)$/
const UNKNOWN_TRADE_KEY_PREFIX = 'invest-trade-idem-v1:'

function intentStorageKey(accountId: string, code: string, price: number, amount: number, date: string): string {
    return `${UNKNOWN_TRADE_KEY_PREFIX}${accountId}|${code}|BUY|${Number(price).toFixed(4)}|${Math.abs(amount)}|${date}`
}

function getOrCreateIntentKey(accountId: string, code: string, price: number, amount: number, date: string): string {
    try {
        const stored = sessionStorage.getItem(intentStorageKey(accountId, code, price, amount, date))
        if (stored) return stored
    } catch { /* ignore */ }
    if (!currentClientRequestId) {
        currentClientRequestId = newClientRequestId()
    }
    return currentClientRequestId
}

function saveUnknownOutcomeKey(accountId: string, code: string, price: number, amount: number, date: string, reqId: string) {
    try {
        sessionStorage.setItem(intentStorageKey(accountId, code, price, amount, date), reqId)
    } catch { /* ignore */ }
}

function clearUnknownOutcomeKey(accountId: string, code: string, price: number, amount: number, date: string) {
    try {
        sessionStorage.removeItem(intentStorageKey(accountId, code, price, amount, date))
    } catch { /* ignore */ }
}

const handleSubmit = async () => {
    if (submitting.value || lookingUp.value) return
    const code = normalizeTsCode(form.value.ts_code)
    if (!currentAccountId.value || !code || !form.value.name) {
        ElMessage.error('请填写完整的股票信息')
        return
    }
    if (!CANONICAL_TS_CODE_RE.test(code)) {
        ElMessage.error('股票代码必须为标准格式（如 600519.SH / 000001.SZ / 830799.BJ / 00700.HK），请先点「查询」或补全交易所后缀')
        return
    }
    const reqId = getOrCreateIntentKey(currentAccountId.value, code, form.value.price, form.value.amount, form.value.date)
    currentClientRequestId = reqId
    // 发送前即持久化幂等键：即便请求在途时刷新页面或网络超时，重录同一笔仍复用同一幂等键
    saveUnknownOutcomeKey(currentAccountId.value, code, form.value.price, form.value.amount, form.value.date, reqId)
    submitting.value = true
    const snapshot = {
        accountId: currentAccountId.value,
        ts_code: code,
        name: form.value.name,
        price: form.value.price,
        amount: form.value.amount,
        date: form.value.date,
        remarks: form.value.remarks || '新增买入',
        client_request_id: reqId,
    }
    try {
        const res = await api.post(`/api/transactions/${encodeURIComponent(snapshot.accountId)}`, {
            ts_code: snapshot.ts_code,
            name: snapshot.name,
            trans_type: 'BUY',
            price: snapshot.price,
            amount: snapshot.amount,
            date: snapshot.date,
            remarks: snapshot.remarks,
            client_request_id: snapshot.client_request_id,
        })
        if (res.data.status === 'success') {
            clearUnknownOutcomeKey(snapshot.accountId, snapshot.ts_code, snapshot.price, snapshot.amount, snapshot.date)
            currentClientRequestId = newClientRequestId()
            ElMessage.success(`买入 ${snapshot.name} 成功！`)
            emit('update:visible', false)
            emit('success')
        } else {
            ElMessage.error(res.data.message || '买入失败')
        }
    } catch (e: any) {
        const status = e?.response?.status
        if (!status || status >= 500) {
            // 网络超时或 5xx 结果未知：持久化幂等键，关闭重开后重录同一笔仍复用同一幂等键
            saveUnknownOutcomeKey(snapshot.accountId, snapshot.ts_code, snapshot.price, snapshot.amount, snapshot.date, snapshot.client_request_id)
        } else if (status >= 400 && status < 500 && status !== 409) {
            clearUnknownOutcomeKey(snapshot.accountId, snapshot.ts_code, snapshot.price, snapshot.amount, snapshot.date)
        }
        ElMessage.error(e.response?.data?.detail || '买入请求失败')
    } finally {
        submitting.value = false
    }
}
</script>

<style scoped>
.text-green { color: var(--success-color); font-weight: bold; }
.trade-estimate { background: var(--bg-secondary); border-radius: 8px; padding: 12px; }
.est-row { display: flex; justify-content: space-between; padding: 4px 0; }
.est-row.total { border-top: 1px solid var(--border-color); margin-top: 8px; padding-top: 8px; font-weight: bold; }
</style>
