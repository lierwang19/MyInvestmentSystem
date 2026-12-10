<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { displayPreviewNumber as number, localPreviewService } from '../services/localPreview'
import type { KlinePreview, LatestPreview, PriceBasis, ValuationPreview } from '../services/localPreview'

const code = ref('600000.SH')
const asOf = ref(new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai' }).format(new Date()))
const basis = ref<PriceBasis>('qfq_affine')
const activeCode = ref('')
const loading = ref(false)
const latest = ref<LatestPreview | null>(null)
const chart = ref<KlinePreview | null>(null)
const valuation = ref<ValuationPreview | null>(null)
const errors = ref({ latest: '', chart: '', valuation: '' })
let generation = 0
let controller: AbortController | undefined
const quote = computed(() => latest.value?.data[activeCode.value])
const financial = computed(() => valuation.value?.data[valuation.value.data.length - 1])
const previewPe = computed(() => financial.value?.pe ?? financial.value?.pe_candidate)
const peIsCandidate = computed(() => financial.value?.pe == null && financial.value?.pe_candidate != null)
const reasons = computed(() => {
    const diagnostics = valuation.value?.metadata.diagnostics ?? []
    return diagnostics[diagnostics.length - 1]?.missing_reasons ?? []
})
const peReason = computed(() => reasons.value.includes('positive_ttm_profit_missing') ? '正利润数据不可用'
    : reasons.value.includes('disclosed_financial_report_missing') ? '财报数据待补齐'
        : reasons.value.includes('current_total_shares_not_verified') ? '股本口径待验收' : '暂不可用')

async function load() {
    const request = ++generation
    controller?.abort()
    controller = new AbortController()
    const selected = code.value.trim().toUpperCase()
    activeCode.value = selected
    latest.value = null; chart.value = null; valuation.value = null
    errors.value = { latest: '', chart: '', valuation: '' }
    loading.value = true
    const results = await Promise.allSettled([
        localPreviewService.latest(selected, asOf.value, controller.signal),
        localPreviewService.kline(selected, asOf.value, basis.value, controller.signal),
        localPreviewService.valuation(selected, asOf.value, controller.signal),
    ])
    if (request !== generation) return
    const [priceResult, chartResult, valuationResult] = results
    const message = (reason: unknown) => reason instanceof Error && reason.name !== 'TypeError'
        ? reason.message : '无法连接预览服务，请检查服务是否启动。'
    if (priceResult.status === 'fulfilled') latest.value = priceResult.value
    else errors.value.latest = message(priceResult.reason)
    if (chartResult.status === 'fulfilled') chart.value = chartResult.value
    else errors.value.chart = message(chartResult.reason)
    if (valuationResult.status === 'fulfilled') valuation.value = valuationResult.value
    else errors.value.valuation = message(valuationResult.reason)
    loading.value = false
}
onMounted(load)
onUnmounted(() => { generation++; controller?.abort() })
</script>

<template>
    <main class="local-preview">
        <header><p class="eyebrow">只读验收 · 线上数据源未切换</p><h1>本地数据预览</h1>
            <p>最新价使用原价。图表可选择复权口径，缺失数据不以零代替。</p></header>
        <form class="query" @submit.prevent="load">
            <label>股票代码<input v-model="code" required maxlength="9" placeholder="600000.SH" aria-label="股票代码"></label>
            <label>截止日期<input v-model="asOf" required type="date" aria-label="截止日期"></label>
            <label>图表价格<select v-model="basis" aria-label="图表价格口径"><option value="qfq_affine">前复权（等差）</option>
                <option value="qfq_ratio">前复权（等比）</option><option value="raw">原价</option></select></label>
            <button type="submit">{{ loading ? '查询中…' : '查询' }}</button>
        </form>
        <h2>{{ activeCode || '等待查询' }} <span class="candidate">候选数据</span></h2>
        <section class="cards" aria-label="价格与估值">
            <article><h3>最新成交价 · 原价</h3>
                <p v-if="errors.latest" class="error" role="alert">{{ errors.latest }}</p>
                <template v-else-if="quote"><strong data-testid="latest-price">{{ number(quote.price) }}</strong>
                    <p>价格日期：{{ quote.price_date }}</p>
                    <p v-if="!quote.is_exact_date" class="warning">沿用最近成交价，并非截止日价格</p>
                    <p class="muted">{{ quote.source === 'official' ? '官网日线' : '客户端历史日线' }}</p></template>
                <p v-else>{{ loading ? '读取中…' : '暂无价格' }}</p>
            </article>
            <article><h3>PB</h3><p v-if="errors.valuation" class="error" role="alert">{{ errors.valuation }}</p>
                <template v-else><strong data-testid="pb">{{ number(financial?.pb) }}</strong>
                    <p v-if="!loading && financial?.pb == null" class="warning">净资产数据不可用</p>
                    <p v-if="financial" class="muted">价格日期：{{ financial.date }}</p></template></article>
            <article><h3>PE TTM</h3><p v-if="errors.valuation" class="error" role="alert">{{ errors.valuation }}</p>
                <template v-else><strong data-testid="pe">{{ number(previewPe) }}</strong>
                    <p v-if="peIsCandidate" class="warning">当日股本交叉核对候选</p>
                    <p v-else-if="!loading && financial?.pe == null" class="warning">{{ peReason }}</p>
                </template></article>
        </section>
        <section class="history"><h2>最近 30 条 K 线</h2>
            <p v-if="errors.chart" class="error" role="alert">{{ errors.chart }}</p>
            <template v-else-if="chart?.data.length"><p class="muted">{{ chart.metadata.price_basis === 'raw' ? '原价' : '前复权参考价格' }}
                <span v-if="chart.metadata.anchor_date"> · 复权锚点：{{ chart.metadata.anchor_date }}</span></p>
                <div class="table-wrap"><table><thead><tr><th>日期</th><th>开盘</th><th>最高</th><th>最低</th><th>收盘</th></tr></thead>
                    <tbody><tr v-for="bar in chart.data" :key="bar.date"><td>{{ bar.date }}</td><td>{{ number(bar.open) }}</td>
                        <td>{{ number(bar.high) }}</td><td>{{ number(bar.low) }}</td><td>{{ number(bar.close) }}</td></tr></tbody></table></div></template>
            <p v-else>{{ loading ? '读取中…' : '暂无 K 线记录' }}</p>
        </section>
    </main>
</template>

<style scoped>
.local-preview{max-width:1080px;margin:auto;padding:36px 24px;color:#243445;font-family:system-ui,sans-serif;background:#f6f8fa;min-height:100vh;box-sizing:border-box}
h1{font-size:28px;margin:8px 0}h2{font-size:19px;margin:24px 0 16px}h3{font-size:14px;font-weight:500;margin:0 0 14px;color:#526274}p{font-size:14px;line-height:1.6}
.eyebrow{color:#30685b;font-size:13px}.query{display:flex;flex-wrap:wrap;gap:16px;align-items:end;margin-top:28px;padding:20px;background:white;border:1px solid #dde4e9;border-radius:12px}
label{display:flex;flex-direction:column;gap:8px;font-size:13px}input,select,button{font:inherit;padding:10px 12px;border:1px solid #b8c4cd;border-radius:6px;background:white;color:inherit}button{background:#245f52;color:white;border-color:#245f52;cursor:pointer;min-width:100px}
.cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:16px}.cards article,.history{background:white;border:1px solid #dde4e9;border-radius:12px;padding:20px}.cards strong{font-size:30px;font-variant-numeric:tabular-nums}.candidate{font-size:12px;background:#e8efed;color:#30685b;padding:4px 8px;border-radius:4px;margin-left:8px}
.muted{color:#657586}.warning{color:#8a5909}.error{color:#b12f35}.history{margin-top:24px}.history h2{margin-top:0}.table-wrap{overflow:auto}table{width:100%;border-collapse:collapse;font-size:14px;font-variant-numeric:tabular-nums}th,td{padding:12px;border-bottom:1px solid #e8edf0;text-align:right}th:first-child,td:first-child{text-align:left}
@media(max-width:680px){.cards{grid-template-columns:1fr}.local-preview{padding:24px 16px}.query label{width:100%}.query button{width:100%}}
</style>
