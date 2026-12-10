<template>
  <section class="dm-root">
    <!-- ── Layer 1 & 2: Health Verdict, Contextual Actions & Layered Diagnostics ── -->
    <div class="dm-card">
      <div class="dm-card-head">
        <div class="dm-head-copy">
          <h3 class="dm-title">数据健康诊断与维护</h3>
          <p class="dm-subtitle">平时由后台自动完成采集、核验与估值；仅当下方提示缺口或链路异常时才需在此手动维护。</p>
        </div>
        <div class="dm-scope-bar">
          <el-select
            v-model="scope"
            size="small"
            style="width: 150px"
            aria-label="股票范围"
            @change="onScopeChange"
          >
            <el-option label="全市场" value="universe" />
            <el-option label="持仓及优选池" value="focus" />
          </el-select>
          <el-button size="small" :loading="checking" @click="check">检查数据缺口</el-button>
        </div>
      </div>

      <!-- Conclusion Banner -->
      <div v-if="verdict" class="dm-verdict" :class="'is-' + verdict.level">
        <span class="dm-verdict-dot" aria-hidden="true"></span>
        <div class="dm-verdict-copy">
          <div class="dm-verdict-title">{{ verdict.title }}</div>
          <p class="dm-verdict-desc">{{ verdict.detail }}</p>
        </div>
      </div>

      <el-alert v-if="error" type="error" :title="error" :closable="false" class="dm-alert" />

      <el-alert
        v-if="diagnosis?.risk_missing"
        type="warning"
        title="风险数据缺失：评分暂停，保留现有股票池。"
        :closable="false"
        class="dm-alert"
      />

      <!-- Key Metadata Pills -->
      <div v-if="diagnosis" class="dm-diag-meta">
        <div class="dm-meta-pills">
          <span class="dm-meta-pill">收盘价 <strong class="mono">{{ diagnosis.as_of }}</strong></span>
          <span class="dm-meta-pill">财报核验 <strong class="mono">{{ diagnosis.financial_as_of || diagnosis.as_of }}</strong></span>
          <span class="dm-meta-pill">
            {{ scope === 'universe' ? '全市场' : '持仓及优选池' }}
            <strong class="mono">{{ formatCount(diagnosis.total) }}</strong> 只{{ diagBreakdownText }}
          </span>
          <span v-if="diagnosis.summary" class="dm-meta-pill dm-meta-pill--accent">
            已算 PB <strong class="mono">{{ formatCount(diagnosis.summary.pb_computed) }}</strong> 只（正 {{ formatCount(diagnosis.summary.pb_verified) }}）
            · 已算 PE <strong class="mono">{{ formatCount(diagnosis.summary.pe_computed) }}</strong> 只（正 {{ formatCount(diagnosis.summary.pe_verified) }}）
          </span>
          <span v-if="!diagnosis.risk_missing && diagnosis.risk_data?.count" class="dm-meta-pill">
            风险库 <strong class="mono">{{ formatCount(diagnosis.risk_data.count) }}</strong> 只
          </span>
        </div>
      </div>

      <!-- Contextual Action Toolbar -->
      <div class="dm-action-bar">
        <div class="dm-action-group">
          <span class="dm-step-badge">1</span>
          <el-button
            :type="diagnosis?.repairable ? 'primary' : 'default'"
            size="small"
            :disabled="busy || !diagnosis || !diagnosis.repairable"
            @click="prepare('repair')"
          >补齐缺失数据</el-button>
          <span class="dm-action-hint">
            {{
              diagnosis
                ? (diagnosis.repairable ? '存在行情缺口或财务包待同步，点击自动补齐' : '行情与官方财务包已最新，无须补数')
                : '请先检查缺口'
            }}
          </span>
        </div>

        <span class="dm-divider" aria-hidden="true"></span>

        <div class="dm-action-group">
          <span class="dm-step-badge">2</span>
          <el-select v-model="target" size="small" style="width: 145px" aria-label="计算目标">
            <el-option label="重新计算估值" value="valuation" />
            <el-option label="重新计算评分" value="scoring" />
          </el-select>
          <el-button
            :type="valuationPendingCount > 0 && target === 'valuation' ? 'primary' : 'default'"
            size="small"
            :disabled="busy"
            @click="prepare('recalculate')"
          >重新计算</el-button>
          <span class="dm-action-hint">
            {{
              valuationPendingCount > 0
                ? `有 ${valuationPendingCount} 只估值待刷新`
                : '改评分配置或补数后按需重算（不联网）'
            }}
          </span>
        </div>
      </div>

      <!-- Layered Diagnosis Details -->
      <div v-if="diagnosis" class="dm-layers">
        <!-- Layer A: Action Required -->
        <div v-if="actionItems.length" class="dm-layer">
          <div class="dm-layer-head">
            <span class="dm-layer-title is-warn">需维护处理的缺口</span>
            <span class="dm-layer-sub">{{ actionItems.length }} 项待处理</span>
          </div>
          <el-table :data="actionItems" size="small">
            <el-table-column prop="label" label="检查项" min-width="150" />
            <el-table-column prop="count" label="数量" width="84" align="right">
              <template #default="{ row }">
                <span class="dm-count-pill mono is-nonzero">{{ formatCount(row.count) }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="reason" label="原因及建议操作" min-width="260" />
            <el-table-column label="样本" min-width="170">
              <template #default="{ row }">
                <span class="mono dm-samples">{{ row.samples?.slice(0, 5).join('、') || '—' }}</span>
              </template>
            </el-table-column>
          </el-table>
        </div>

        <!-- Layer B: Objective Stock Exceptions (Auto-Isolated) -->
        <div v-if="attentionItems.length" class="dm-layer">
          <div class="dm-layer-head">
            <span class="dm-layer-title">个股客观例外 · 系统已自动处理（无需补数）</span>
            <span class="dm-layer-sub">{{ attentionItems.length }} 类</span>
          </div>
          <el-table :data="attentionItems" size="small">
            <el-table-column prop="label" label="情况" min-width="150" />
            <el-table-column prop="count" label="数量" width="84" align="right">
              <template #default="{ row }">
                <span class="dm-count-pill mono is-info">{{ formatCount(row.count) }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="reason" label="说明" min-width="260" />
            <el-table-column label="样本" min-width="170">
              <template #default="{ row }">
                <span class="mono dm-samples">{{ row.samples?.slice(0, 5).join('、') || '—' }}</span>
              </template>
            </el-table-column>
          </el-table>

          <div v-if="diagnosis.verification_details?.length" class="dm-diag-notes">
            <p
              v-for="item in diagnosis.verification_details"
              :key="item.metric + item.reason"
              class="dm-note"
            >
              {{ item.label }}：{{ item.count }} 只（样本：{{ item.samples.join('、') }}）
            </p>
          </div>
        </div>

        <!-- Layer C: Normal Business Rules (Collapsed Summary Bar) -->
        <div class="dm-normal-strip">
          <div class="dm-normal-head">
            <span class="dm-normal-summary">{{ normalSummaryText }}</span>
            <button
              v-if="normalItems.length"
              type="button"
              class="dm-filter-toggle"
              @click="showNormalItems = !showNormalItems"
            >
              {{ showNormalItems ? '收起明细' : `展开明细 (${normalItems.length})` }}
            </button>
          </div>
          <div v-if="showNormalItems && normalItems.length" class="dm-normal-table">
            <el-table :data="normalItems" size="small">
              <el-table-column prop="label" label="正常规则项" min-width="170" />
              <el-table-column prop="count" label="数量" width="84" align="right">
                <template #default="{ row }">
                  <span class="dm-count-pill mono is-zero">{{ formatCount(row.count) }}</span>
                </template>
              </el-table-column>
              <el-table-column prop="reason" label="规则说明" min-width="250" />
              <el-table-column label="样本" min-width="160">
                <template #default="{ row }">
                  <span class="mono dm-samples">{{ row.samples?.slice(0, 5).join('、') || '—' }}</span>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </div>
      </div>
    </div>

    <!-- ── Layer 2: Full-width Manual Jobs History ── -->
    <div class="dm-card">
      <div class="dm-panel-head">
        <span class="dm-panel-title">手动维护任务记录</span>
        <span class="dm-panel-sub">
          {{ workerStatusLabel(worker?.status) }} · 最近备份
          <span class="mono" :title="lastBackup?.result?.directory || ''">{{ displayShortTime(lastBackup?.created_at) }}</span>
          · 最近 {{ jobs.length }} 条
        </span>
      </div>
      <el-table :data="jobs" size="small" max-height="360" empty-text="暂无维护任务">
        <el-table-column label="任务" width="120">
          <template #default="{ row }">{{ labels[row.kind] || row.kind }}</template>
        </el-table-column>
        <el-table-column label="发起时间" width="115">
          <template #default="{ row }">
            <span class="mono dm-time-cell">{{ displayShortTime(row.requested_at) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="88">
          <template #default="{ row }">
            <span class="dm-status-pill" :class="'js-' + row.status">
              {{ statuses[row.status] || row.status }}
            </span>
          </template>
        </el-table-column>
        <el-table-column prop="message" label="结果" min-width="240" show-overflow-tooltip />
        <el-table-column label="详情" width="76" align="center">
          <template #default="{ row }">
            <el-button size="small" @click="detail = row">查看</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <!-- ── Layer 3: Advanced Maintenance (Low-frequency Troubleshooting) ── -->
    <div class="dm-card dm-card--compact">
      <details class="dm-advanced">
        <summary class="dm-advanced-summary">
          <span>高级维护（低频排障工具）</span>
          <span class="dm-advanced-hint">指定来源重抓、估值口径校验、手动数据库备份</span>
        </summary>
        <div class="dm-advanced-body">
          <div class="dm-adv-row dm-adv-row--top">
            <div class="dm-adv-info">
              <strong>指定来源重抓</strong>
              <p>仅在主通道异常或需补旧兼容表时使用；重抓前会先预览范围与影响。</p>
            </div>
            <div class="dm-adv-controls">
              <el-select v-model="source" size="small" style="width: 165px" aria-label="重抓来源">
                <el-option label="通达信官网" value="official" />
                <el-option label="Windows 通达信" value="desktop" />
                <el-option label="Tushare" value="tushare" />
                <el-option label="AkShare 备用接口" value="akshare" />
              </el-select>
              <el-date-picker
                v-model="range"
                size="small"
                type="daterange"
                value-format="YYYY-MM-DD"
                start-placeholder="开始日期"
                end-placeholder="结束日期"
                style="max-width: 250px"
              />
              <el-button size="small" :disabled="busy" @click="prepare('regrab')">预览指定来源重抓</el-button>
            </div>
            <p class="dm-note">
              通达信官网与 Windows 按单个交易日全市场包采集（起止请选择同一天）；Tushare/AkShare 可按日期范围补旧兼容表，不覆盖已验收原始价。
            </p>
          </div>

          <div class="dm-adv-row dm-adv-row--split">
            <div class="dm-adv-info">
              <strong>估值口径校验</strong>
              <p>可选：采集其他来源作为对照并导入已验收股本，不改变通达信为准的计算口径。</p>
            </div>
            <el-button size="small" :disabled="busy" @click="prepare('validation')">校验估值口径</el-button>
          </div>

          <div class="dm-adv-row dm-adv-row--split">
            <div class="dm-adv-info">
              <strong>创建完整数据库备份</strong>
              <p>
                系统每日发布前已自动备份双库；如需在大范围重抓前额外留存回退点，可手动触发完整备份与校验（最近备份：
                <span class="mono">{{ displayShortTime(lastBackup?.created_at) }}</span>）。
              </p>
            </div>
            <el-button size="small" :disabled="busy" :loading="backingUp" @click="triggerBackup">
              创建完整数据库备份
            </el-button>
          </div>
        </div>
      </details>
    </div>

    <!-- ── Preview Dialog ── -->
    <el-dialog v-model="previewVisible" title="执行范围与影响" width="min(620px, 95vw)">
      <div v-if="plan" class="dm-dialog-body">
        <div class="dm-kv-grid">
          <div class="dm-kv"><span>操作</span><strong>{{ plan.label }} · {{ formatCount(plan.total) }} 只</strong></div>
          <div class="dm-kv"><span>日期范围</span><strong class="mono">{{ plan.options.start }} 至 {{ plan.options.end }}</strong></div>
          <div class="dm-kv">
            <span>数据来源</span>
            <strong>{{ kind === 'recalculate' ? '正式库内数据，不联网采集' : sourceLabels[plan.options.source] }}</strong>
          </div>
        </div>
        <p class="dm-dialog-text">{{ plan.impact }}</p>
        <p v-if="kind !== 'recalculate' && plan.source_scope" class="dm-dialog-text">{{ plan.source_scope }}</p>
        <el-alert v-if="plan.blocked" type="warning" :title="plan.blocked" :closable="false" />
        <p v-else-if="kind === 'repair'" class="dm-note">只补检查到的缺失输入；补数后需单独重新计算。</p>
      </div>
      <template #footer>
        <el-button @click="previewVisible = false">取消</el-button>
        <el-button type="primary" :disabled="!!plan?.blocked || busy" :loading="submitting" @click="execute">执行任务</el-button>
      </template>
    </el-dialog>

    <!-- ── Job Detail Dialog ── -->
    <el-dialog :model-value="!!detail" title="任务详情" width="min(680px, 95vw)" @close="detail = null">
      <div v-if="detail" class="dm-dialog-body">
        <div class="dm-detail-head">
          <strong>{{ labels[detail.kind] || detail.kind }}</strong>
          <span class="dm-status-pill" :class="'js-' + detail.status">
            {{ statuses[detail.status] || detail.status }}
          </span>
        </div>
        <p class="dm-dialog-text">{{ detail.message }}</p>
        <div v-if="detail.options" class="dm-kv-grid">
          <div class="dm-kv">
            <span>范围</span>
            <strong>{{ detail.options.scope === 'focus' ? '持仓及优选池' : '全市场' }}</strong>
          </div>
          <div class="dm-kv">
            <span>日期</span>
            <strong class="mono">{{ detail.options.start }} 至 {{ detail.options.end }}</strong>
          </div>
        </div>
        <p v-if="detail.result?.rows != null" class="dm-dialog-text">写入估值：{{ detail.result.rows }} 行</p>
        <p v-if="detail.result?.pb" class="dm-dialog-text">
          PB 已验证 {{ detail.result.pb.verified || 0 }} 只；PE 已验证 {{ detail.result.pe?.verified || 0 }} 只；其他状态在检查列表中单列。
        </p>
        <p v-if="detail.result?.unavailable_count" class="dm-dialog-text">
          输入不可用：{{ detail.result.unavailable_count }} 只 · {{ detail.result.unavailable?.join('、') }}
        </p>
        <template v-if="detail.result?.inputs">
          <p class="dm-dialog-text">
            行情补数目标 {{ detail.result.inputs.price_targets }} 只；财务补数目标 {{ detail.result.inputs.financial_targets }} 只。
          </p>
          <p v-if="detail.result.inputs.unsupported?.length" class="dm-dialog-text">
            当前接口不支持：{{ detail.result.inputs.unsupported.join('、') }}
          </p>
          <p v-if="detail.result.inputs.conflict_count" class="dm-dialog-text">
            来源冲突：{{ detail.result.inputs.conflict_count }} 条，已保留原值并留存核对记录。
          </p>
          <p v-if="detail.result.inputs.fetch_errors?.length" class="dm-dialog-text">
            {{ detail.result.inputs.fetch_errors.join('；') }}
          </p>
          <p class="dm-note">补数后请再次检查缺口，按需执行重新计算。</p>
        </template>
        <p v-if="detail.result?.directory" class="dm-dialog-text mono">备份目录：{{ detail.result.directory }}</p>
      </div>
    </el-dialog>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import api from '../api'

const emit = defineEmits<{ 'busy-change': [value: boolean] }>()

const scope = ref('universe')
const target = ref('valuation')
const source = ref('official')
const range = ref<string[]>([])
const diagnosis = ref<any>(null)
const dcState = ref<any>(null)
const plan = ref<any>(null)
const detail = ref<any>(null)
const showNormalItems = ref(false)

const preparing = ref(false)
const checking = ref(false)
const submitting = ref(false)
const backingUp = ref(false)
const previewVisible = ref(false)
const error = ref('')
const kind = ref('')
const jobs = ref<any[]>([])
const worker = ref<any>(null)
const lastBackup = ref<any>(null)

let timer: ReturnType<typeof setTimeout> | undefined
let disposed = false
let polling = false
let checkRequest = 0

const labels: Record<string, string> = {
  repair: '补齐缺失数据',
  recalculate: '重新计算',
  regrab: '指定来源重抓',
  validation: '校验估值口径',
  official: '通达信官网',
  desktop: 'Windows 备用',
  financial: '刷新财务',
  backup: '数据库备份',
}

const statuses: Record<string, string> = {
  queued: '排队中',
  running: '运行中',
  done: '完成',
  warning: '部分完成',
  error: '失败',
}

const sourceLabels: Record<string, string> = {
  auto: '按数据类型使用主备来源',
  official: '通达信官网',
  desktop: 'Windows 通达信',
  tushare: 'Tushare',
  akshare: 'AkShare 备用接口',
}

const workerStatusLabel = (status?: string) => ({
  idle: '进程空闲',
  running: '执行中',
  error: '异常',
}[status || ''] || '进程在线')

const formatCount = (n?: number | null) => (n == null ? '—' : String(n))

const displayShortTime = (value?: string) => {
  if (!value) return '暂无记录'
  return new Date(value).toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

function itemCategory(item: any): 'action_required' | 'attention' | 'normal_info' {
  if (item?.category) return item.category
  if (item?.key === 'price' || item?.key === 'valuation_pending') return 'action_required'
  if (item?.key === 'financial' || item?.key === 'financial_stale' || item?.key === 'financial_fields') {
    return diagnosis.value?.repairable ? 'action_required' : 'attention'
  }
  if (item?.key === 'unmatched' || item?.key === 'verification_pending') return 'attention'
  return 'normal_info'
}

const nonZeroItems = computed(() =>
  (diagnosis.value?.items || []).filter((item: any) => (item.count || 0) > 0)
)

const actionItems = computed(() =>
  nonZeroItems.value.filter((item: any) => itemCategory(item) === 'action_required')
)

const attentionItems = computed(() =>
  nonZeroItems.value.filter((item: any) => itemCategory(item) === 'attention')
)

const normalItems = computed(() =>
  nonZeroItems.value.filter((item: any) => itemCategory(item) === 'normal_info')
)

const valuationPendingCount = computed(() => {
  const item = (diagnosis.value?.items || []).find((i: any) => i.key === 'valuation_pending')
  return item?.count || 0
})

const diagBreakdownText = computed(() => {
  const d = diagnosis.value
  if (!d || !d.total) return ''
  const countByKey = (k: string) => (d.items || []).find((i: any) => i.key === k)?.count || 0
  const suspended = countByKey('no_trade')
  const unmatched = countByKey('unmatched')
  const priceGap = countByKey('price')
  const traded = Math.max(0, d.total - suspended - unmatched - priceGap)
  const parts = [`成交 ${formatCount(traded)}`]
  if (suspended > 0) parts.push(`停牌 ${formatCount(suspended)}`)
  if (unmatched > 0) parts.push(`未匹配 ${formatCount(unmatched)}`)
  if (priceGap > 0) parts.push(`缺价 ${formatCount(priceGap)}`)
  return `（${parts.join(' · ')}）`
})

const normalSummaryText = computed(() => {
  if (!normalItems.value.length) return '正常业务规则检查项均为 0'
  const parts = normalItems.value.map((i: any) => `${i.label} ${formatCount(i.count)} 只`)
  return `正常业务规则单列（无需维护）：${parts.join(' · ')}`
})

const verdict = computed(() => {
  const st = dcState.value
  const errors: string[] = []
  if (st?.worker?.status === 'error') errors.push('工作进程异常')
  if (st?.publisher?.status === 'error') errors.push(`盘后行情发布失败（${st.publisher.message || '请查看记录'}）`)
  if (st?.financial_manifest?.status === 'error') errors.push(`官网财务巡检失败（${st.financial_manifest.message || '待重试'}）`)
  if (st?.valuation_auto?.status === 'error') errors.push(`自动估值失败（${st.valuation_auto.message || '待重试'}）`)
  if (st?.market_pb_auto?.status === 'error') errors.push(`每日整体 PB 失败（${st.market_pb_auto.message || '待重试'}）`)

  if (errors.length) {
    return {
      level: 'err',
      title: '后台自动链路存在异常，需要排查或手动干预',
      detail: `${errors.join('；')}。可查看下方「手动维护任务记录」或使用高级维护工具排查。`,
    }
  }

  const d = diagnosis.value
  if (!d) return null

  const scopeLabel = scope.value === 'universe' ? '全市场' : '持仓及优选池'
  if (d.repairable) {
    const reasons: string[] = []
    const priceItem = (d.items || []).find((i: any) => i.key === 'price')
    if (priceItem?.count > 0) reasons.push(`${formatCount(priceItem.count)} 只缺少当日行情`)
    if (d.financial_refresh_needed) reasons.push('官网财务包尚未核验同步至最新')
    const suffix = valuationPendingCount.value > 0
      ? `；补齐后请再执行「2. 重新计算」。`
      : '。'
    return {
      level: 'warn',
      title: '发现可补齐的数据缺口，请点击「1. 补齐缺失数据」',
      detail: `${scopeLabel}检查发现：${reasons.join('，')}${suffix}`,
    }
  }

  if (valuationPendingCount.value > 0) {
    return {
      level: 'warn',
      title: `输入数据已齐备，有 ${formatCount(valuationPendingCount.value)} 只股票估值待重新计算`,
      detail: '正式库行情与财报已到位，请直接点击「2. 重新计算」（选择重新计算估值），不联网抓数。',
    }
  }

  if (d.risk_missing) {
    return {
      level: 'warn',
      title: '行情与估值已就绪，但风险数据缺失',
      detail: '选股评分已保护性暂停并保留现有股票池；日常行情与估值无需补数。',
    }
  }

  const verificationPending = (d.items || []).find((i: any) => i.key === 'verification_pending')?.count || 0
  if (verificationPending > 0) {
    return {
      level: 'warn',
      title: `仍有 ${formatCount(verificationPending)} 只估值待校验`,
      detail: '这些标的的估值尚未通过校验，相关结果留空；请查看明细并按需执行高级维护中的口径校验。',
    }
  }

  if (!d.total || st?.ready === false || st?.valuation?.fresh === false) {
    return {
      level: 'warn',
      title: '当日行情发布或估值快照尚未就绪',
      detail: '请检查采集发布记录和估值日期；当前状态不能视为全市场数据已齐备。',
    }
  }

  return {
    level: 'ok',
    title: `${scopeLabel} ${formatCount(d.total)} 只 A 股核心数据与估值已就绪，当前无需维护`,
    detail: `收盘行情（${d.as_of}）、官网财务包（${d.financial_as_of || d.as_of}）与估值快照均已同步${attentionItems.value.length ? '；下方列出的少量个股客观例外已自动安全隔离，无需重复补抓' : ''}。`,
  }
})

const busy = computed(() =>
  preparing.value || submitting.value || jobs.value.some(j => ['queued', 'running'].includes(j.status))
)

watch(busy, value => emit('busy-change', !!value), { immediate: true })

function onScopeChange() {
  diagnosis.value = null
  previewVisible.value = false
  plan.value = null
  check()
}

async function check() {
  const request = ++checkRequest
  const selectedScope = scope.value
  checking.value = true
  error.value = ''
  try {
    const response = await api.get('/api/system/data-center/diagnostics', {
      params: { scope: selectedScope },
    })
    if (!disposed && request === checkRequest && selectedScope === scope.value) {
      diagnosis.value = response.data.data
    }
  } catch (e: any) {
    if (!disposed && request === checkRequest) error.value = e.response?.data?.detail || '缺口检查失败'
  } finally {
    if (request === checkRequest) checking.value = false
  }
}

async function refresh() {
  if (polling || disposed) return
  polling = true
  try {
    const state = await api.get('/api/system/data-center')
    if (!disposed) {
      const wasBusy = jobs.value.some(j => ['queued', 'running'].includes(j.status))
      const payload = state.data.data || {}
      dcState.value = payload
      jobs.value = payload.jobs || []
      worker.value = payload.worker || null
      lastBackup.value = payload.last_backup || null
      if (wasBusy && !jobs.value.some(j => ['queued', 'running'].includes(j.status))) {
        await check()
      }
    }
  } catch {
    /* Existing data remains visible; the API interceptor shows failures. */
  } finally {
    polling = false
    if (!disposed) timer = setTimeout(refresh, 10000)
  }
}

async function prepare(action: string) {
  if (busy.value) return
  preparing.value = true
  kind.value = action
  const options: any = {
    scope: scope.value,
    target: target.value,
    source: action === 'regrab' ? source.value : 'auto',
  }
  if (action === 'regrab' && range.value?.length === 2) {
    options.start = range.value[0]
    options.end = range.value[1]
  }
  try {
    const response = await api.post('/api/system/data-center/preview', { kind: action, options })
    if (disposed || options.scope !== scope.value) return
    plan.value = response.data.data
    previewVisible.value = true
  } catch (e: any) {
    ElMessage.warning(e.response?.data?.detail || '任务范围检查失败')
  } finally {
    preparing.value = false
  }
}

async function execute() {
  submitting.value = true
  try {
    const response = await api.post('/api/system/data-center/jobs', {
      kind: plan.value.kind,
      options: plan.value.options,
    })
    if (response.data.status === 'warning') {
      ElMessage.warning(response.data.message)
    } else {
      ElMessage.success('任务已排队')
      previewVisible.value = false
      jobs.value = [response.data.data, ...jobs.value.filter(j => j.id !== response.data.data.id)]
      diagnosis.value = null
    }
    if (timer) clearTimeout(timer)
    await refresh()
  } catch {
    /* The API interceptor presents the error; keep the preview for retry. */
  } finally {
    submitting.value = false
  }
}

async function triggerBackup() {
  backingUp.value = true
  try {
    const response = await api.post('/api/system/data-center/jobs', { kind: 'backup' })
    if (response.data.status === 'warning') ElMessage.warning(response.data.message)
    else ElMessage.success('数据库备份任务已排队')
    if (timer) clearTimeout(timer)
    await refresh()
  } catch {
    /* The API interceptor presents the error. */
  } finally {
    backingUp.value = false
  }
}

onMounted(() => {
  refresh()
  check()
})

onUnmounted(() => {
  disposed = true
  if (timer) clearTimeout(timer)
})
</script>

<style scoped>
.dm-root {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.dm-root :deep(.el-button--small.el-button--primary) {
  padding: 5px 11px;
  border-radius: 6px;
  height: 24px;
}

.mono {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

.dm-card {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  box-shadow: var(--glass-shadow);
  padding: 16px 18px;
  min-width: 0;
}

.dm-card--compact {
  padding: 0;
  overflow: hidden;
}

.dm-card-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding-bottom: 14px;
  border-bottom: 1px solid var(--border-color);
}

.dm-title {
  margin: 0 0 4px;
  font-size: 14.5px;
  font-weight: 600;
  color: var(--text-color);
}

.dm-subtitle {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
}

.dm-scope-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* ── Verdict Banner ── */
.dm-verdict {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-top: 14px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: rgba(128, 128, 128, 0.04);
}

.dm-verdict.is-ok {
  border-left: 3px solid var(--success-color);
  background: rgba(48, 209, 88, 0.07);
}

.dm-verdict.is-warn {
  border-left: 3px solid var(--warning-color);
  background: rgba(245, 158, 11, 0.08);
}

.dm-verdict.is-err {
  border-left: 3px solid var(--danger-color);
  background: rgba(255, 69, 58, 0.08);
}

.dm-verdict-dot {
  width: 9px;
  height: 9px;
  margin-top: 5px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--text-muted);
}

.dm-verdict.is-ok .dm-verdict-dot {
  background: var(--success-color);
  box-shadow: 0 0 0 4px rgba(48, 209, 88, 0.14);
}

.dm-verdict.is-warn .dm-verdict-dot {
  background: var(--warning-color);
  box-shadow: 0 0 0 4px rgba(245, 158, 11, 0.14);
}

.dm-verdict.is-err .dm-verdict-dot {
  background: var(--danger-color);
  box-shadow: 0 0 0 4px rgba(255, 69, 58, 0.14);
}

.dm-verdict-copy {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.dm-verdict-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-color);
}

.dm-verdict-desc {
  margin: 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-secondary);
}

.dm-alert {
  margin-top: 12px;
  border-radius: 8px;
}

/* ── Diagnosis Meta ── */
.dm-diag-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 12px;
}

.dm-meta-pills {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.dm-meta-pill {
  font-size: 12px;
  color: var(--text-secondary);
  padding: 3px 9px;
  border-radius: 7px;
  background: rgba(128, 128, 128, 0.07);
}

.dm-meta-pill strong {
  color: var(--text-color);
  font-weight: 600;
}

.dm-meta-pill--accent {
  background: var(--primary-glow);
  color: var(--primary-color);
}

.dm-meta-pill--accent strong {
  color: var(--primary-color);
}

/* ── Action Toolbar ── */
.dm-action-bar {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  padding: 12px 14px;
  margin: 12px 0 0;
  border-radius: 10px;
  background: rgba(128, 128, 128, 0.04);
  border: 1px solid var(--border-color);
}

.dm-action-group {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.dm-step-badge {
  width: 20px;
  height: 20px;
  border-radius: 6px;
  background: var(--primary-glow);
  color: var(--primary-color);
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 11px;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}

.dm-action-hint {
  font-size: 12px;
  color: var(--text-muted);
}

.dm-divider {
  width: 1px;
  height: 22px;
  background: var(--border-color);
}

/* ── Layered Diagnostics ── */
.dm-layers {
  display: flex;
  flex-direction: column;
  gap: 12px;
  margin-top: 14px;
}

.dm-layer {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.dm-layer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.dm-layer-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-secondary);
}

.dm-layer-title.is-warn {
  color: var(--warning-color);
}

.dm-layer-sub {
  font-size: 11.5px;
  color: var(--text-muted);
}

.dm-normal-strip {
  padding: 10px 12px;
  border-radius: 9px;
  border: 1px dashed var(--border-color);
  background: rgba(128, 128, 128, 0.025);
}

.dm-normal-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.dm-normal-summary {
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.5;
}

.dm-normal-table {
  margin-top: 10px;
}

.dm-filter-toggle {
  border: 1px solid var(--border-color);
  background: transparent;
  color: var(--text-secondary);
  font-size: 12px;
  padding: 3px 10px;
  border-radius: 7px;
  cursor: pointer;
  font-family: inherit;
  transition: all 0.15s ease;
  white-space: nowrap;
}

.dm-filter-toggle:hover {
  color: var(--primary-color);
  border-color: rgba(10, 132, 255, 0.35);
  background: var(--primary-glow);
}

.dm-count-pill {
  display: inline-block;
  min-width: 28px;
  text-align: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
}

.dm-count-pill.is-zero {
  color: var(--text-muted);
  background: rgba(128, 128, 128, 0.08);
}

.dm-count-pill.is-info {
  color: var(--primary-color);
  background: var(--primary-glow);
}

.dm-count-pill.is-nonzero {
  color: var(--warning-color);
  background: rgba(245, 158, 11, 0.14);
}

.dm-samples {
  font-size: 11.5px;
  color: var(--text-secondary);
}

.dm-diag-notes {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.dm-note {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.55;
  color: var(--text-muted);
}

/* ── Advanced Maintenance Accordion ── */
.dm-advanced {
  overflow: hidden;
}

.dm-advanced-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 13px 18px;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-color);
  cursor: pointer;
  user-select: none;
  list-style: none;
}

.dm-advanced-summary::-webkit-details-marker {
  display: none;
}

.dm-advanced-summary::before {
  content: '▸';
  display: inline-block;
  margin-right: 6px;
  color: var(--text-muted);
  transition: transform 0.16s ease;
}

.dm-advanced[open] .dm-advanced-summary::before {
  transform: rotate(90deg);
}

.dm-advanced-hint {
  font-size: 11.5px;
  font-weight: 400;
  color: var(--text-muted);
  margin-left: auto;
}

.dm-advanced-body {
  padding: 14px 18px 16px;
  border-top: 1px solid var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.dm-adv-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.dm-adv-row--top {
  flex-direction: column;
  align-items: stretch;
}

.dm-adv-row--split {
  padding-top: 12px;
  border-top: 1px dashed var(--border-color);
}

.dm-adv-info strong {
  display: block;
  font-size: 12.5px;
  color: var(--text-color);
  margin-bottom: 3px;
}

.dm-adv-info p {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
}

.dm-adv-controls {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* ── Jobs Panel & Status Pills ── */
.dm-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding-bottom: 11px;
  margin-bottom: 12px;
  border-bottom: 1px solid var(--border-color);
}

.dm-panel-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-color);
}

.dm-panel-sub {
  font-size: 11.5px;
  color: var(--text-muted);
}

.dm-time-cell {
  font-size: 11.5px;
  color: var(--text-secondary);
}

.dm-status-pill {
  display: inline-block;
  font-size: 11px;
  font-weight: 600;
  padding: 2px 7px;
  border-radius: 6px;
  white-space: nowrap;
}

.js-done {
  color: var(--success-color);
  background: rgba(48, 209, 88, 0.12);
}

.js-running, .js-queued {
  color: var(--primary-color);
  background: var(--primary-glow);
}

.js-warning {
  color: var(--warning-color);
  background: rgba(245, 158, 11, 0.14);
}

.js-error {
  color: var(--danger-color);
  background: rgba(255, 69, 58, 0.12);
}

/* ── Dialogs ── */
.dm-dialog-body {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.dm-detail-head {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 14px;
}

.dm-kv-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 8px;
}

.dm-kv {
  padding: 8px 10px;
  border-radius: 8px;
  background: rgba(128, 128, 128, 0.05);
  border: 1px solid var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 12px;
}

.dm-kv span {
  font-size: 11px;
  color: var(--text-muted);
}

.dm-dialog-text {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--text-secondary);
}

/* ── Light theme ── */
[data-theme="light"] .dm-action-bar,
[data-theme="light"] .dm-normal-strip {
  background: rgba(15, 23, 42, 0.02);
}

[data-theme="light"] .dm-verdict.is-ok {
  background: rgba(22, 163, 74, 0.06);
}

[data-theme="light"] .dm-verdict.is-warn {
  background: rgba(217, 119, 6, 0.06);
}

[data-theme="light"] .dm-verdict.is-err {
  background: rgba(220, 38, 38, 0.06);
}

/* ── Responsive ── */
@media (max-width: 640px) {
  .dm-divider {
    display: none;
  }
  .dm-advanced-hint {
    display: none;
  }
}
</style>
