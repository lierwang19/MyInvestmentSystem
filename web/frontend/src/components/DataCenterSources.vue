<template>
  <section class="dcs-root" v-loading="loading && !state">
    <el-alert v-if="error" type="error" :title="error" :closable="false" class="dcs-alert" />

    <template v-if="state">
      <!-- ── Hero Readiness Strip ── -->
      <div class="dcs-hero" :class="state.ready ? 'is-ready' : 'is-pending'">
        <div class="dcs-hero-main">
          <span class="dcs-hero-dot" aria-hidden="true"></span>
          <div class="dcs-hero-copy">
            <div class="dcs-hero-title">
              {{ state.ready
                ? `最新交易日 ${state.expected_date} 数据已发布到正式库${state.raw_coverage?.universe_total ? `（全市场 ${formatCount(state.raw_coverage.universe_total)} 只）` : ''}`
                : `正式库尚未发布 ${state.expected_date} 数据，请查看下方采集及发布结果` }}
            </div>
            <div class="dcs-hero-sub">
              <span>系统各页面统一读取</span>
              <code class="dcs-db-pill">data/market.db</code>
              <span class="dcs-hero-sep">·</span>
              <span>下方通道仅负责采集并验收后入库</span>
            </div>
          </div>
        </div>
        <div class="dcs-hero-actions">
          <span v-if="busy" class="dcs-busy-pill">
            <span class="dcs-busy-dot"></span>
            任务排队/运行中
          </span>
          <el-button size="small" :loading="loading" @click="refresh">刷新状态</el-button>
        </div>
      </div>

      <!-- ── Missing market.db Bootstrap Onboarding Card ── -->
      <div v-if="state.database_exists === false" class="dcs-bootstrap-card">
        <div class="dcs-bootstrap-copy">
          <div class="dcs-bootstrap-title">尚未检测到本地行情库 data/market.db</div>
          <div class="dcs-bootstrap-desc">
            你可以直接将已有的 <code>market.db</code> 复制到 <code>{{ state.database_path || 'data/market.db' }}</code>（约 10 秒自动识别）；如果没有现成文件，也可以点击右侧按钮从通达信官网自动拉取并从零初始化本地行情库（首次需 10~30 分钟，取决于网速）。
          </div>
        </div>
        <el-button type="primary" size="small" :disabled="busy" @click="submit('bootstrap')">
          从零初始化本地行情库
        </el-button>
      </div>

      <!-- ── Inline Risk / Diagnostic Warnings ── -->
      <div v-if="state.risk_data_missing || state.diagnostic_error" class="dcs-warnings">
        <div v-if="state.risk_data_missing" class="dcs-warn-strip">
          <span class="dcs-warn-badge">风险数据缺失</span>
          <span>选股结果不能代表全市场筛选结论，已记录待处理。</span>
        </div>
        <div v-if="state.diagnostic_error" class="dcs-warn-strip">
          <span class="dcs-warn-badge">诊断未完成</span>
          <span>正式库诊断尚未完成，请查看任务记录。</span>
        </div>
      </div>

      <!-- ── Row 1: 3-Column Core Data KPIs ── -->
      <div class="dcs-grid-3">
        <!-- 1. A股盘后行情 -->
        <article class="dcs-kpi-card">
          <div class="dcs-kpi-head">
            <span class="dcs-kpi-label">A 股盘后行情</span>
            <span class="dcs-pill" :class="state.ready ? 'pill-ok' : 'pill-warn'">
              {{ state.ready ? '已更新' : '待更新' }}
            </span>
          </div>
          <div class="dcs-kpi-primary mono">
            {{ state.raw_coverage?.latest_date || '—' }}
            <small v-if="state.raw_coverage?.universe_total" class="mono">
              全市场 {{ formatCount(state.raw_coverage.universe_total) }} 只
            </small>
          </div>
          <div class="dcs-kpi-meta">
            <template v-if="state.raw_coverage?.universe_total">
              <span>当日成交 <strong>{{ formatCount(state.raw_coverage.latest_traded_count ?? state.raw_coverage.traded_count) }}</strong> 只</span>
              <span> · 停牌 <strong>{{ formatCount(state.raw_coverage.suspended_count ?? 0) }}</strong> 只</span>
              <span v-if="(state.raw_coverage.unmatched_count ?? 0) > 0">
                · 未匹配 <strong>{{ formatCount(state.raw_coverage.unmatched_count) }}</strong> 只
              </span>
              <span v-if="(state.raw_coverage.missing_count ?? 0) > 0" class="dcs-cov-warn">
                · 缺失 <strong>{{ formatCount(state.raw_coverage.missing_count) }}</strong> 只
              </span>
            </template>
            <span v-else>当日成交 <strong>{{ formatCount(state.raw_coverage?.traded_count) }}</strong> 只（沪深 A 股）</span>
          </div>
          <p class="dcs-kpi-foot">
            Windows 备用：{{ state.windows_ready ? '当日验收通过' : '未就绪，不影响官网主通道' }}
          </p>
          <div class="dcs-kpi-action">
            <el-button size="small" :disabled="busy" @click="submit('official')">刷新盘后行情</el-button>
          </div>
        </article>

        <!-- 2. 财务与当前 PB -->
        <article class="dcs-kpi-card">
          <div class="dcs-kpi-head">
            <span class="dcs-kpi-label">财务与当前 PB</span>
            <span class="dcs-pill" :class="state.financial?.fresh ? 'pill-ok' : 'pill-warn'">
              {{ state.financial?.fresh ? '已同步' : '需刷新' }}
            </span>
          </div>
          <div class="dcs-kpi-primary">
            {{ formatReportPeriod(state.financial?.periods?.[0]?.source_key) }}
            <small
              v-if="state.financial?.coverage"
              class="mono"
              :title="`正式库该报告期共 ${formatCount(state.financial?.periods?.[0]?.count)} 条记录`"
            >
              {{ formatCount(state.financial.coverage.covered) }}/{{ formatCount(state.financial.coverage.total) }} 只
            </small>
            <small v-else-if="state.financial?.periods?.[0]?.count" class="mono">
              {{ formatCount(state.financial.periods[0].count) }} 条
            </small>
          </div>
          <div v-if="state.financial?.coverage" class="dcs-kpi-meta">
            <span
              v-if="state.financial.coverage.missing === 0 && state.financial.coverage.stale === 0 && !(state.financial.coverage.unmatched > 0)"
              class="dcs-cov-ok"
            >当期全覆盖 {{ formatCount(state.financial.coverage.total) }} 只</span>
            <span
              v-else
              :class="state.financial.coverage.missing > 0 || !state.financial?.fresh ? 'dcs-cov-warn' : ''"
              :title="financialGapTooltip(state.financial.coverage)"
            >
              已披露 <strong>{{ formatCount(state.financial.coverage.covered) }}</strong> 只
              <template v-if="state.financial.coverage.missing > 0"> · 缺失 <strong>{{ formatCount(state.financial.coverage.missing) }}</strong> 只</template>
              <template v-if="state.financial.coverage.stale > 0"> · 旧期 <strong>{{ formatCount(state.financial.coverage.stale) }}</strong> 只</template>
              <template v-if="(state.financial.coverage.unmatched ?? 0) > 0"> · 未匹配 <strong>{{ formatCount(state.financial.coverage.unmatched) }}</strong> 只</template>
            </span>
          </div>
          <p v-if="state.financial_manifest?.status === 'error'" class="dcs-kpi-foot is-warn">
            官网财务清单检查失败，系统将自动重试。
          </p>
          <p v-else class="dcs-kpi-foot">
            最近同步：{{ displayShortTime(state.financial?.checked_at) }} · {{ state.financial_manifest?.status === 'ok' ? '官网清单已核验' : '官网清单待核验' }}
          </p>
          <div class="dcs-kpi-action">
            <el-button size="small" :disabled="busy" @click="submit('financial')">刷新财务数据</el-button>
          </div>
        </article>

        <!-- 3. 估值与选股 -->
        <article class="dcs-kpi-card">
          <div class="dcs-kpi-head">
            <span class="dcs-kpi-label">估值与选股</span>
            <span
              class="dcs-pill"
              :class="state.risk_data_missing || !state.valuation?.fresh ? 'pill-warn' : 'pill-ok'"
            >
              {{ state.risk_data_missing
                ? '风险数据缺失'
                : (state.valuation ? (state.valuation.fresh ? '已更新' : '待重算') : '待计算') }}
            </span>
          </div>
          <div class="dcs-kpi-primary mono">
            {{ state.valuation?.latest_date || (state.risk_data?.count ? `风险库 ${formatCount(state.risk_data.count)} 只` : '—') }}
            <small v-if="state.valuation?.total" class="mono">
              全市场 {{ formatCount(state.valuation.total) }} 只
            </small>
          </div>
          <div class="dcs-kpi-meta">
            <template v-if="state.valuation">
              <div>
                已算 PB <strong>{{ formatCount(state.valuation.pb_count) }}</strong> 只<template v-if="state.valuation.pb_positive_count != null">（正 {{ formatCount(state.valuation.pb_positive_count) }} / 负 {{ formatCount(state.valuation.pb_negative_count ?? 0) }}）</template>
                · 已算 PE <strong>{{ formatCount(state.valuation.pe_count) }}</strong> 只<template v-if="state.valuation.pe_positive_count != null">（正 {{ formatCount(state.valuation.pe_positive_count) }} / 负 {{ formatCount(state.valuation.pe_negative_count ?? 0) }}）</template>
              </div>
              <div v-if="(state.valuation.uncomputed_count ?? 0) > 0" class="dcs-kpi-submeta">
                停牌/旧报/未匹配 <strong>{{ formatCount(state.valuation.uncomputed_count) }}</strong> 只暂不计算
              </div>
            </template>
            <span v-else-if="!state.risk_data_missing && state.risk_data?.count">
              风险库 <strong>{{ formatCount(state.risk_data.count) }}</strong> 只
            </span>
            <span v-else>
              PB/PE 以正式库通达信数据为准
            </span>
          </div>
          <p class="dcs-kpi-foot">
            <template v-if="(!state.risk_data_missing && state.risk_data?.count) || state.valuation?.market_pb_date">
              <span v-if="!state.risk_data_missing && state.risk_data?.count">风险库 {{ formatCount(state.risk_data.count) }} 只</span>
              <span v-if="!state.risk_data_missing && state.risk_data?.count && state.valuation?.market_pb_date"> · </span>
              <span v-if="state.valuation?.market_pb_date">整体 PB {{ state.valuation.market_pb_date }} · </span>
            </template>
            估值以通达信财报与已验收股本为准，已扫描高风险标的严格剔除。
          </p>
          <div class="dcs-kpi-action">
            <el-button size="small" @click="emit('open-maintenance')">前往诊断与重算</el-button>
            <el-button
              size="small"
              :loading="scanningRisk"
              :disabled="busy || scanningRisk"
              @click="refreshRiskFlags"
            >
              刷新风险库
            </el-button>
          </div>
        </article>
      </div>

      <!-- ── Row 2: 3-Column Aligned Panels (Channels / Publications / HK & IPO) ── -->
      <div class="dcs-grid-3 dcs-lower-align">
        <!-- Col 1: Collection Channels -->
        <div class="dcs-panel">
          <div class="dcs-panel-head">
            <span class="dcs-panel-title">采集通道</span>
            <span class="dcs-panel-sub">{{ state.providers?.length || 0 }} 个数据源</span>
          </div>
          <div class="dcs-channel-list">
            <article v-for="provider in state.providers" :key="provider.id" class="dcs-channel-item">
              <div class="dcs-channel-top">
                <div class="dcs-channel-name-wrap">
                  <strong class="dcs-channel-name">{{ provider.name }}</strong>
                  <el-tag size="small" :type="provider.id === 'official' ? 'success' : 'info'" effect="plain">
                    {{ provider.role }}
                  </el-tag>
                </div>
                <el-button
                  v-if="provider.id === 'official' || provider.id === 'desktop'"
                  size="small"
                  :disabled="busy"
                  @click="submit(provider.id)"
                >
                  {{ provider.id === 'official' ? '补跑官网下载' : '采集 Windows 备用' }}
                </el-button>
              </div>
              <div v-if="provider.id === 'official' || provider.id === 'desktop'" class="dcs-channel-meta">
                <span>
                  最近采集：<strong class="mono">{{ state.channels?.[provider.id]?.latest?.target_date || '暂无记录' }}</strong>
                </span>
                <span class="dcs-channel-sep">·</span>
                <span>
                  验收：
                  <span class="dcs-status-text" :class="captureClass(state.channels?.[provider.id]?.latest?.status)">
                    {{ captureLabel(state.channels?.[provider.id]?.latest?.status) }}
                  </span>
                </span>
              </div>
              <p v-else class="dcs-channel-note">
                保留原采集能力，可通过「诊断与维护」的高级维护补跑，不覆盖已验收原始价。
              </p>
            </article>
          </div>
        </div>

        <!-- Col 2: Publications History -->
        <div class="dcs-panel">
          <div class="dcs-panel-head">
            <span class="dcs-panel-title">正式库发布记录</span>
            <span class="dcs-panel-sub">最近 {{ recentPublications.length }} 次</span>
          </div>
          <el-table
            :data="recentPublications"
            size="small"
            empty-text="尚无发布记录"
            class="dcs-pub-table"
          >
            <el-table-column label="来源" min-width="96">
              <template #default="{ row }">
                <span class="dcs-source-chip" :class="'src-' + row.source">
                  {{ kindLabel(row.source) }}
                </span>
              </template>
            </el-table-column>
            <el-table-column prop="as_of" label="数据日期" width="98">
              <template #default="{ row }">
                <span class="mono dcs-time-text">{{ formatSlashDate(row.as_of) }}</span>
              </template>
            </el-table-column>
            <el-table-column label="发布时间" min-width="115">
              <template #default="{ row }">
                <span class="mono dcs-time-text" :title="displayTime(row.published_at)">
                  {{ displayShortTime(row.published_at) }}
                </span>
              </template>
            </el-table-column>
          </el-table>
        </div>

        <!-- Col 3: Auxiliary Slot (HK & IPO) -->
        <slot name="auxiliary" />
      </div>
    </template>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import api from '../api'
import { stockPoolService } from '../services/stockPool'

const emit = defineEmits<{ 'open-maintenance': [] }>()

const state = ref<any>(null)
const error = ref('')
const loading = ref(false)
const submitting = ref(false)
const scanningRisk = ref(false)
let disposed = false
let timer: ReturnType<typeof setTimeout> | undefined

const busy = computed(() =>
  submitting.value || state.value?.jobs?.some((j: any) => ['queued', 'running'].includes(j.status))
)

const recentPublications = computed(() => (state.value?.publications || []).slice(0, 8))

const kindLabel = (kind: string) => ({
  official: '通达信官网',
  desktop: 'Windows 备用',
  official_financial: '官网财务',
  financial: '刷新财务',
  backup: '完整数据库备份',
}[kind] || kind)

const captureLabel = (value: string) => ({
  passed: '通过',
  failed: '失败',
  pending_comparison: '待独立对照',
  running: '采集中',
  difference: '存在差异',
}[value] || '暂无结果')

const captureClass = (value: string) => ({
  passed: 'st-ok',
  failed: 'st-err',
  running: 'st-run',
  pending_comparison: 'st-warn',
  difference: 'st-warn',
}[value] || 'st-muted')

const displayTime = (value?: string) =>
  value ? new Date(value).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '暂无记录'

const formatSlashDate = (value?: string) => (value ? String(value).replace(/-/g, '/') : '—')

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

const formatCount = (n?: number | null) => (n == null ? '—' : String(n))

const formatReportPeriod = (sourceKey?: string) => {
  if (!sourceKey) return '—'
  const clean = String(sourceKey).replace(/-/g, '')
  const match = clean.match(/^(\d{4})(0331|0630|0930|1231)$/)
  if (!match) return sourceKey
  const [, year, mmdd] = match
  const labels: Record<string, string> = {
    '0331': '一季报',
    '0630': '中报',
    '0930': '三季报',
    '1231': '年报',
  }
  const label = mmdd ? labels[mmdd] : undefined
  return year && label ? `${year}年${label}` : sourceKey
}

const financialGapTooltip = (cov: any) => {
  const parts: string[] = []
  if (cov?.missing_samples?.length) parts.push(`缺失样本：${cov.missing_samples.join('、')}`)
  if (cov?.stale_samples?.length) parts.push(`旧期样本：${cov.stale_samples.join('、')}`)
  return parts.join('；') || '可在「诊断与维护」查看明细'
}

async function refresh() {
  if (loading.value || disposed) return
  if (timer) clearTimeout(timer)
  loading.value = true
  try {
    const response = await api.get('/api/system/data-center')
    if (!disposed) {
      state.value = response.data.data
      error.value = ''
    }
  } catch {
    if (!disposed) error.value = '暂时无法读取数据中心状态'
  } finally {
    loading.value = false
    if (!disposed) timer = setTimeout(refresh, 10000)
  }
}

async function submit(kind: string) {
  submitting.value = true
  try {
    const response = await api.post('/api/system/data-center/jobs', { kind })
    if (response.data.status === 'warning') ElMessage.warning(response.data.message)
    else ElMessage.success('任务已排队，可在「诊断与维护」的任务记录中查看进度')
    await refresh()
  } catch {
    /* The shared API interceptor presents the error. */
  } finally {
    submitting.value = false
  }
}

async function refreshRiskFlags() {
  if (scanningRisk.value) return
  scanningRisk.value = true
  try {
    const res = await stockPoolService.scanRiskFlags('tdx', false)
    if (['warning', 'running', 'started'].includes(res.data?.status)) {
      ElMessage.warning(res.data.message || '风险库已更新（含部分提示）')
    } else {
      ElMessage.success(res.data?.message || '全市场风险库已刷新')
    }
    await refresh()
  } catch {
    /* The shared API interceptor presents the error. */
  } finally {
    scanningRisk.value = false
  }
}

onMounted(refresh)
onUnmounted(() => {
  disposed = true
  if (timer) clearTimeout(timer)
})
</script>

<style scoped>
.dcs-root {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.dcs-alert {
  border-radius: 10px;
}

.mono {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

/* ── Hero Readiness Strip ── */
.dcs-hero {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  flex-wrap: wrap;
  padding: 14px 18px;
  border-radius: 12px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  box-shadow: var(--glass-shadow);
}

.dcs-hero.is-ready {
  border-left: 3px solid var(--success-color);
}

.dcs-hero.is-pending {
  border-left: 3px solid var(--warning-color);
}

.dcs-hero-main {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
}

.dcs-hero-dot {
  width: 10px;
  height: 10px;
  border-radius: 50%;
  flex-shrink: 0;
  background: var(--warning-color);
  box-shadow: 0 0 0 4px rgba(255, 214, 10, 0.14);
}

.dcs-hero.is-ready .dcs-hero-dot {
  background: var(--success-color);
  box-shadow: 0 0 0 4px rgba(48, 209, 88, 0.14);
}

.dcs-hero-copy {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}

.dcs-hero-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-color);
  line-height: 1.4;
}

.dcs-hero-sub {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--text-muted);
}

.dcs-db-pill {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 5px;
  background: var(--primary-glow);
  color: var(--primary-color);
}

.dcs-hero-sep {
  opacity: 0.45;
}

.dcs-hero-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
}

.dcs-busy-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 500;
  color: var(--warning-color);
  padding: 3px 10px;
  border-radius: 999px;
  background: rgba(255, 214, 10, 0.1);
}

.dcs-busy-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--warning-color);
  animation: dcs-pulse 1.2s ease-in-out infinite;
}

@keyframes dcs-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}

/* ── Inline Warnings ── */
.dcs-warnings {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.dcs-warn-strip {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: 9px 14px;
  border-radius: 10px;
  font-size: 12.5px;
  color: var(--text-secondary);
  background: rgba(245, 158, 11, 0.08);
  border: 1px solid rgba(245, 158, 11, 0.22);
}

.dcs-warn-badge {
  font-size: 11px;
  font-weight: 600;
  color: var(--warning-color);
  padding: 2px 7px;
  border-radius: 5px;
  background: rgba(245, 158, 11, 0.14);
  white-space: nowrap;
}

/* ── Unified 3-Column Grid (Row 1 & Row 2 aligned) ── */
.dcs-grid-3 {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.dcs-lower-align {
  align-items: stretch;
}

.dcs-kpi-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 16px 18px;
  border-radius: 12px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  box-shadow: var(--glass-shadow);
  min-width: 0;
}

.dcs-kpi-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.dcs-kpi-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-secondary);
}

.dcs-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  white-space: nowrap;
}

.pill-ok {
  color: var(--success-color);
  background: rgba(48, 209, 88, 0.12);
}

.pill-warn {
  color: var(--warning-color);
  background: rgba(245, 158, 11, 0.13);
}

.dcs-kpi-primary {
  font-size: 20px;
  font-weight: 700;
  color: var(--text-color);
  letter-spacing: -0.02em;
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
}

.dcs-kpi-primary small {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
}

.dcs-kpi-meta {
  font-size: 12px;
  color: var(--text-secondary);
  min-width: 0;
}

.dcs-kpi-meta strong {
  color: var(--text-color);
  font-weight: 600;
}

.dcs-kpi-submeta {
  margin-top: 3px;
  font-size: 11.5px;
  color: var(--text-muted);
}

.dcs-cov-ok {
  color: var(--success-color);
  font-weight: 500;
}

.dcs-cov-warn {
  color: var(--warning-color);
  cursor: help;
}

.dcs-cov-warn strong {
  color: var(--warning-color);
}

.dcs-kpi-foot {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-muted);
}

.dcs-kpi-foot.is-warn {
  color: var(--warning-color);
}

.dcs-kpi-action {
  margin-top: auto;
  padding-top: 6px;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

/* ── Row 2 Panels ── */
.dcs-panel {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  box-shadow: var(--glass-shadow);
  padding: 16px 18px;
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.dcs-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 12px;
  margin-bottom: 12px;
  border-bottom: 1px solid var(--border-color);
}

.dcs-panel-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-color);
}

.dcs-panel-sub {
  font-size: 11.5px;
  color: var(--text-muted);
}

/* ── Channel Items ── */
.dcs-channel-list {
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.dcs-channel-item {
  padding: 11px 13px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: rgba(128, 128, 128, 0.03);
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.dcs-channel-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.dcs-channel-name-wrap {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.dcs-channel-name {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-color);
}

.dcs-channel-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  font-size: 11.5px;
  color: var(--text-secondary);
}

.dcs-channel-sep {
  opacity: 0.4;
}

.dcs-channel-note {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-muted);
}

.dcs-status-text {
  font-weight: 600;
}
.st-ok { color: var(--success-color); }
.st-err { color: var(--danger-color); }
.st-run { color: var(--primary-color); }
.st-warn { color: var(--warning-color); }
.st-muted { color: var(--text-muted); }

/* ── Publication Chips ── */
.dcs-source-chip {
  display: inline-block;
  font-size: 11px;
  font-weight: 500;
  padding: 2px 7px;
  border-radius: 6px;
  background: rgba(128, 128, 128, 0.1);
  color: var(--text-color);
}

.src-official {
  background: rgba(48, 209, 88, 0.12);
  color: var(--success-color);
}

.src-official_financial {
  background: var(--primary-glow);
  color: var(--primary-color);
}

.dcs-time-text {
  font-size: 11.5px;
  color: var(--text-secondary);
}

/* ── Light theme polish ── */
[data-theme="light"] .dcs-channel-item {
  background: rgba(15, 23, 42, 0.018);
}

[data-theme="light"] .dcs-warn-strip {
  background: rgba(217, 119, 6, 0.06);
  border-color: rgba(217, 119, 6, 0.2);
}

/* ── Responsive ── */
@media (max-width: 1180px) {
  .dcs-grid-3 {
    grid-template-columns: minmax(0, 1fr);
  }
}

@media (max-width: 640px) {
  .dcs-hero {
    padding: 12px 14px;
  }
}

.dcs-bootstrap-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 14px 16px;
  border-radius: 12px;
  border: 1px solid rgba(59, 130, 246, 0.35);
  background: rgba(59, 130, 246, 0.08);
}

.dcs-bootstrap-copy {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.dcs-bootstrap-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-color);
}

.dcs-bootstrap-desc {
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--text-secondary);
}
</style>
