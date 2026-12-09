<template>
  <div class="uc-page">
    <!-- ── Header Center Slot: 数据总览 / 诊断与维护 胶囊标签（与全站账户标签同款样式，左对齐） ── -->
    <Teleport to="#header-center-slot" v-if="headerCenterReady">
      <div class="uc-header-tabs" role="tablist" aria-label="行情与财务功能分区">
        <button
          v-for="tab in tabs"
          :key="tab.key"
          type="button"
          role="tab"
          :aria-selected="activeTab === tab.key"
          :class="['uc-hat-tab', { active: activeTab === tab.key }]"
          @click="activeTab = tab.key"
        >
          {{ tab.label }}
        </button>
      </div>
    </Teleport>

    <!-- ── Header Right Slot: 后台任务运行态 ── -->
    <Teleport to="#header-right-slot" v-if="headerRightReady && anyEtlRunning">
      <span class="uc-live-pill">
        <span class="uc-live-dot"></span>
        后台任务运行中
      </span>
    </Teleport>

    <!-- ── Tab 1: 数据总览 (3 + 3 对齐卡片布局) ── -->
    <div v-show="activeTab === 'overview'" class="uc-panel uc-maint-stack">
      <DataCenterSources @open-maintenance="activeTab = 'maintenance'">
        <template #auxiliary>
          <div class="uc-aux-panel">
            <div class="uc-aux-panel-head">
              <span class="uc-aux-panel-title">港股与打新</span>
              <span class="uc-aux-panel-sub">辅助数据同步</span>
            </div>

            <div class="uc-aux-list">
              <!-- 1. 港股通主档 -->
              <div class="uc-aux-item">
                <div class="uc-aux-item-top">
                  <div class="uc-aux-item-copy">
                    <strong>港股通主档</strong>
                    <span v-if="hkSyncResult" class="uc-aux-stat mono">
                      {{ hkSyncResult.count }} 只 · {{ hkSyncResult.time }}
                    </span>
                    <span v-else class="uc-aux-hint">新浪财经约 2700 只港股标的</span>
                  </div>
                  <el-button size="small" :loading="hkLoading" @click="syncHkStocks">
                    同步港股通
                  </el-button>
                </div>
              </div>

              <!-- 2. 港股通历史日线 -->
              <div class="uc-aux-item">
                <div class="uc-aux-item-top">
                  <div class="uc-aux-item-copy">
                    <strong>港股通历史日线</strong>
                    <span v-if="hkPriceState.status === 'running'" class="uc-aux-stat is-run">
                      运行中：{{ hkPriceState.progress || '拉取中...' }}
                    </span>
                    <span v-else-if="hkPriceState.status === 'done'" class="uc-aux-stat is-ok mono">
                      已写 {{ hkPriceState.rows_written }} 行 · {{ hkPriceState.last_run || '' }}
                    </span>
                    <span v-else-if="hkPriceState.status === 'error'" class="uc-aux-stat is-err">
                      失败：{{ hkPriceState.last_error }}
                    </span>
                    <span v-else class="uc-aux-hint">持仓港股前复权历史日线</span>
                  </div>
                  <el-button
                    size="small"
                    :loading="hkPriceState.status === 'running'"
                    :disabled="anyEtlRunning"
                    @click="triggerHkPriceSync"
                  >
                    {{ hkPriceState.status === 'running' ? '入库中...' : '港股通入库' }}
                  </el-button>
                </div>
              </div>

              <!-- 3. 港股通汇率（上交所） -->
              <div class="uc-aux-item">
                <div class="uc-aux-item-top">
                  <div class="uc-aux-item-copy">
                    <div class="uc-ipo-title-row">
                      <strong>港股通汇率（上交所）</strong>
                      <span v-if="fxStatus" class="uc-ipo-badge is-active mono">
                        {{ fxStatus.effective_rate.toFixed(5) }}
                      </span>
                    </div>
                    <span v-if="fxStatus?.latest_settle" class="uc-aux-hint mono">
                      结算 {{ formatFxDate(fxStatus.latest_settle.trade_date) }}
                      · 买 {{ fxStatus.latest_settle.buy?.toFixed(5) ?? '—' }} / 卖 {{ fxStatus.latest_settle.sell?.toFixed(5) ?? '—' }}
                      <template v-if="fxStatus.total_days"> · 已存 {{ fxStatus.total_days }} 日</template>
                    </span>
                    <span v-else class="uc-aux-hint">用于普通港币柜台（0xxxx.HK）市值折算与历史回放</span>
                  </div>
                  <el-button
                    size="small"
                    :loading="fxSyncing"
                    :disabled="fxSyncing"
                    @click="triggerFxSync"
                  >
                    {{ fxSyncing ? '同步中...' : '同步汇率' }}
                  </el-button>
                </div>
              </div>

              <!-- 4. 股票打新日历 -->
              <div class="uc-aux-item">
                <div class="uc-aux-item-top">
                  <div class="uc-aux-item-copy">
                    <div class="uc-ipo-title-row">
                      <strong>股票打新日历</strong>
                      <span
                        v-if="ipoStatus"
                        class="uc-ipo-badge"
                        :class="ipoStatus.today_count > 0 ? 'is-active' : ''"
                      >
                        今日 {{ ipoStatus.today_count ?? 0 }} · 7日 {{ ipoStatus.total_count ?? 0 }}
                      </span>
                    </div>
                    <span v-if="ipoStatus" class="uc-aux-hint">
                      {{ ipoMarketSummary || '未来 7 天暂无新股' }}
                      <template v-if="ipoStatus.last_updated"> · {{ ipoStatus.last_updated.slice(5, 16) }}</template>
                    </span>
                    <span v-else class="uc-aux-hint">未来 7 天沪深及北交所新股申购</span>
                  </div>
                  <div class="uc-aux-btns">
                    <el-button size="small" :loading="ipoLoading" @click="fetchIpoStatus">刷新</el-button>
                    <el-button
                      size="small"
                      :loading="ipoSyncing"
                      :disabled="ipoSyncing"
                      @click="triggerIpoSync"
                    >
                      {{ ipoSyncing ? '同步中' : '同步' }}
                    </el-button>
                  </div>
                </div>

                <!-- 近期新股明细列表 -->
                <div v-if="ipoStatus?.items?.length" class="uc-ipo-list">
                  <div v-for="item in ipoStatus.items.slice(0, 6)" :key="item.ts_code || item.sub_code" class="uc-ipo-row">
                    <span class="uc-ipo-name">
                      {{ item.name }}
                      <small class="mono">{{ item.sub_code || item.ts_code }}</small>
                    </span>
                    <span class="uc-ipo-meta mono">
                      <span class="uc-ipo-mkt">{{ item.market || item.board }}</span>
                      <span>{{ item.subscribe_date?.slice(5) }}</span>
                      <span v-if="item.issue_price">¥{{ item.issue_price }}</span>
                    </span>
                  </div>
                </div>
              </div>
            </div>
          </div>
        </template>
      </DataCenterSources>

      <section
        v-if="logText || hkLoading || hkPriceState.status === 'running' || ipoSyncing || fxSyncing"
        class="uc-card terminal-card"
      >
        <div class="terminal-bar">
          <div class="terminal-bar-left">
            <span class="terminal-dot" :class="{ 'is-live': hkLoading || hkPriceState.status === 'running' || ipoSyncing || fxSyncing }"></span>
            <span class="terminal-title">港股与打新同步日志</span>
            <span v-if="hkLoading || hkPriceState.status === 'running' || ipoSyncing || fxSyncing" class="terminal-live">运行中</span>
          </div>
          <button v-if="logText" type="button" class="terminal-clear" @click="clearLogs">
            清空
          </button>
        </div>
        <el-input
          v-model="logText"
          :rows="5"
          type="textarea"
          readonly
          class="terminal-input"
          placeholder="港股主档、港股历史日线与打新日历的操作记录会显示在这里。"
          ref="logRef"
        />
      </section>
    </div>

    <!-- ── Tab 2: 诊断与维护 ── -->
    <div v-show="activeTab === 'maintenance'" class="uc-panel uc-maint-stack">
      <DataMaintenance @busy-change="maintenanceBusy = $event" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted, nextTick } from 'vue'
import { ElMessage } from 'element-plus'
import api from '../api'
import { settingsService, type FxRatesStatus } from '../services/settings'
import DataCenterSources from '../components/DataCenterSources.vue'
import DataMaintenance from '../components/DataMaintenance.vue'

type TabKey = 'overview' | 'maintenance'

const tabs: Array<{ key: TabKey; label: string }> = [
  { key: 'overview', label: '数据总览' },
  { key: 'maintenance', label: '诊断与维护' },
]

const activeTab = ref<TabKey>('overview')
const headerCenterReady = ref(false)
const headerRightReady = ref(false)

const LOG_CACHE_KEY = 'invest-upload-logs'
const MAX_LOG_LINES = 200

const logText = ref('')
const logRef = ref<any>(null)

let pageDisposed = false
const maintenanceBusy = ref(false)
const anyEtlRunning = computed(() => maintenanceBusy.value || hkLoading.value || ipoSyncing.value || fxSyncing.value || hkPriceState.value.status === 'running')

const fxStatus = ref<FxRatesStatus | null>(null)
const fxSyncing = ref(false)
const formatFxDate = (raw?: string | null) => {
  if (!raw) return '—'
  if (raw.length === 8) return `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6, 8)}`
  return raw
}

const ipoStatus = ref<any>(null)
const ipoLoading = ref(false)
const ipoSyncing = ref(false)
const ipoMarketSummary = computed(() => {
  const byMarket = ipoStatus.value?.by_market || {}
  const entries = Object.entries(byMarket) as Array<[string, number]>
  return entries.map(([market, count]) => `${market} ${count}只`).join(' · ')
})

const loadLogs = () => {
  logText.value = sessionStorage.getItem(LOG_CACHE_KEY) || ''
}

const clearLogs = () => {
  logText.value = ''
  sessionStorage.removeItem(LOG_CACHE_KEY)
}

const appendLog = (msg: string) => {
  const line = `[${new Date().toLocaleTimeString()}] ${msg}`
  const lines = logText.value ? logText.value.split('\n') : []
  lines.push(line)
  if (lines.length > MAX_LOG_LINES) lines.splice(0, lines.length - MAX_LOG_LINES)
  logText.value = lines.join('\n')
  sessionStorage.setItem(LOG_CACHE_KEY, logText.value)
  nextTick(() => {
    const el = logRef.value?.$el?.querySelector('textarea')
    if (el) el.scrollTop = el.scrollHeight
  })
}

// 港股同步（主档）
const hkLoading = ref(false)
const hkSyncResult = ref<{ count: number; time: string } | null>(null)

// 港股历史日线
interface HkPriceState {
  status: string
  progress: string
  rows_written: number
  last_run: string | null
  last_error: string | null
}
const hkPriceState = ref<HkPriceState>({
  status: 'idle',
  progress: '',
  rows_written: 0,
  last_run: null,
  last_error: null,
})
let hkPricePollTimer: ReturnType<typeof setTimeout> | null = null

const pollHkPriceStatus = async () => {
  if (pageDisposed) return
  try {
    const res = await api.get('/api/system/hk-price-status')
    if (pageDisposed) return
    const wasRunning = hkPriceState.value.status === 'running'
    const d = res.data.data || {}
    hkPriceState.value = {
      status: d.status || 'idle',
      progress: d.progress || '',
      rows_written: d.rows_written ?? 0,
      last_run: d.last_run || null,
      last_error: d.last_error || null,
    }
    if (hkPriceState.value.status === 'running') {
      hkPricePollTimer = setTimeout(pollHkPriceStatus, 3000)
    } else if (wasRunning) {
      if (hkPriceState.value.status === 'error') {
        ElMessage.error('港股入库失败: ' + (hkPriceState.value.last_error || ''))
        appendLog('港股入库失败: ' + (hkPriceState.value.last_error || ''))
      } else {
        ElMessage.success('港股日线入库完成')
        appendLog(`港股日线入库完成，写入 ${hkPriceState.value.rows_written} 行`)
      }
    }
  } catch {
    // A transient status request failure must not leave the page stuck in running.
    hkPricePollTimer = !pageDisposed && hkPriceState.value.status === 'running'
      ? setTimeout(pollHkPriceStatus, 3000)
      : null
  }
}

const triggerHkPriceSync = async () => {
  appendLog('启动港股前复权全历史日线入库...')
  try {
    const res = await api.post('/api/system/sync-hk-prices', {})
    const data = res.data
    if (data.status === 'success') {
      ElMessage.success(data.message)
      appendLog(data.message)
      hkPriceState.value.status = 'running'
      if (hkPricePollTimer) clearTimeout(hkPricePollTimer)
      hkPricePollTimer = setTimeout(pollHkPriceStatus, 2000)
    } else {
      ElMessage.warning(data.message)
      appendLog(data.message)
    }
  } catch (e: any) {
    const msg = e.response?.data?.detail || e.message
    ElMessage.error(`启动失败: ${msg}`)
    appendLog(`港股入库启动失败: ${msg}`)
  }
}

const syncHkStocks = async () => {
  hkLoading.value = true
  appendLog('开始同步港股主档（新浪财经）...')
  try {
    const res = await api.post('/api/hk-stocks/sync')
    const data = res.data
    if (data.status === 'success') {
      hkSyncResult.value = {
        count: data.count ?? 0,
        time: new Date().toLocaleTimeString(),
      }
      ElMessage.success(data.message)
      appendLog(data.message)
    } else {
      ElMessage.warning(data.message)
      appendLog(`港股同步失败: ${data.message}`)
    }
  } catch (e: any) {
    const msg = e.response?.data?.detail || e.message
    ElMessage.error(`同步失败: ${msg}`)
    appendLog(`港股同步失败: ${msg}`)
  } finally {
    hkLoading.value = false
  }
}

const fetchIpoStatus = async () => {
  ipoLoading.value = true
  try {
    const res = await api.get('/api/ipo/calendar?days=7')
    if (res.data.status === 'success') {
      ipoStatus.value = res.data.data
    }
  } catch (e) {
    console.error('fetchIpoStatus error', e)
  } finally {
    ipoLoading.value = false
  }
}

const triggerIpoSync = async () => {
  ipoSyncing.value = true
  appendLog('开始同步股票打新日历...')
  try {
    const res = await api.post('/api/ipo/sync', { days: 7 })
    if (res.data.status === 'success') {
      const rows = res.data?.data?.rows_written ?? 0
      ElMessage.success(`打新日历同步完成，写入 ${rows} 条`)
      appendLog(`打新日历同步完成，写入 ${rows} 条`)
      await fetchIpoStatus()
    } else {
      ElMessage.warning(res.data.message || '打新日历同步失败')
      appendLog(`打新日历同步失败: ${res.data.message || ''}`)
    }
  } catch (e: any) {
    const msg = e.response?.data?.detail || e.message
    ElMessage.error(`同步失败: ${msg}`)
    appendLog(`打新日历同步失败: ${msg}`)
  } finally {
    ipoSyncing.value = false
  }
}

const fetchFxStatus = async () => {
  try {
    const res = await settingsService.getFxRatesStatus()
    if (res.data?.status === 'success') {
      fxStatus.value = res.data.data
    }
  } catch {
    // 静默降级
  }
}

const triggerFxSync = async () => {
  fxSyncing.value = true
  appendLog('开始同步上交所港股通结算/参考汇率...')
  try {
    const res = await settingsService.syncFxRates()
    if (res.data?.status === 'success') {
      fxStatus.value = res.data.data
      const msg = res.data.message || '上交所港股通汇率已同步'
      ElMessage.success(msg)
      appendLog(`${msg}（生效汇率 ${res.data.data?.effective_rate?.toFixed?.(5) ?? '—'}）`)
    } else {
      ElMessage.warning(res.data?.message || '港股通汇率同步失败')
      appendLog(`港股通汇率同步失败: ${res.data?.message || ''}`)
    }
  } catch (e: any) {
    const msg = e.response?.data?.detail || e.message || '请稍后重试'
    ElMessage.error(`同步失败: ${msg}`)
    appendLog(`港股通汇率同步失败: ${msg}`)
  } finally {
    fxSyncing.value = false
  }
}

onMounted(() => {
  pageDisposed = false
  headerCenterReady.value = !!document.getElementById('header-center-slot')
  headerRightReady.value = !!document.getElementById('header-right-slot')
  loadLogs()
  pollHkPriceStatus()
  fetchFxStatus()
  fetchIpoStatus()
})

onUnmounted(() => {
  pageDisposed = true
  if (hkPricePollTimer) {
    clearTimeout(hkPricePollTimer)
    hkPricePollTimer = null
  }
})
</script>

<style scoped>
.uc-page {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.mono {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

/* ── Header Tabs（与全站 .header-account-tabs / .hat-tab 样式完全一致） ── */
.uc-header-tabs {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-color);
}

.uc-hat-tab {
  position: relative;
  height: 28px;
  display: inline-flex;
  align-items: center;
  padding: 0 12px;
  border-radius: 7px;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--text-muted);
  cursor: pointer;
  transition: background 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
  white-space: nowrap;
  user-select: none;
  border: 0;
  background: transparent;
  font-family: inherit;
}

.uc-hat-tab:hover {
  color: var(--text-secondary);
}

.uc-hat-tab.active {
  background: rgba(255, 255, 255, 0.12);
  color: #f8fafc;
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
}

[data-theme="light"] .uc-header-tabs {
  background: rgba(15, 23, 42, 0.045);
}

[data-theme="light"] .uc-hat-tab.active {
  background: #ffffff;
  color: #0f172a;
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.10);
}

.uc-live-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--success-color);
  padding: 3px 10px;
  border-radius: 999px;
  background: rgba(48, 209, 88, 0.12);
}

.uc-live-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--success-color);
  animation: uc-pulse 1.2s ease-in-out infinite;
}

@keyframes uc-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}

/* ── Row 2 Col 3: HK & IPO Combined Panel ── */
.uc-aux-panel {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  box-shadow: var(--glass-shadow);
  padding: 16px 18px;
  min-width: 0;
  display: flex;
  flex-direction: column;
}

.uc-aux-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 12px;
  margin-bottom: 12px;
  border-bottom: 1px solid var(--border-color);
}

.uc-aux-panel-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-color);
}

.uc-aux-panel-sub {
  font-size: 11.5px;
  color: var(--text-muted);
}

.uc-aux-list {
  display: flex;
  flex-direction: column;
  gap: 9px;
}

.uc-aux-item {
  padding: 11px 13px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: rgba(128, 128, 128, 0.03);
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.uc-aux-item-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.uc-aux-item-copy {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
}

.uc-aux-item-copy strong {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-color);
}

.uc-aux-hint {
  font-size: 11.5px;
  color: var(--text-muted);
}

.uc-aux-stat {
  font-size: 11.5px;
  color: var(--text-secondary);
}

.uc-aux-stat.is-ok { color: var(--success-color); }
.uc-aux-stat.is-run { color: var(--primary-color); }
.uc-aux-stat.is-err { color: var(--danger-color); }

.uc-aux-btns {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}

.uc-ipo-title-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.uc-ipo-badge {
  font-size: 10.5px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.12);
  color: var(--text-secondary);
}

.uc-ipo-badge.is-active {
  background: rgba(48, 209, 88, 0.14);
  color: var(--success-color);
}

.uc-ipo-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
  padding-top: 7px;
  border-top: 1px dashed var(--border-color);
}

.uc-ipo-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  font-size: 11.5px;
}

.uc-ipo-name {
  color: var(--text-color);
  font-weight: 500;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.uc-ipo-name small {
  color: var(--text-muted);
  margin-left: 4px;
  font-size: 10.5px;
}

.uc-ipo-meta {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--text-secondary);
  font-size: 11px;
  flex-shrink: 0;
}

.uc-ipo-mkt {
  padding: 0 5px;
  border-radius: 4px;
  background: rgba(128, 128, 128, 0.1);
  font-family: inherit;
  font-size: 10.5px;
}

/* ── Maintenance Stack & Terminal Card ── */
.uc-maint-stack {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.uc-card {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  box-shadow: var(--glass-shadow);
}

.terminal-card {
  padding: 0;
  overflow: hidden;
}

.terminal-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 14px;
  background: rgba(255, 255, 255, 0.025);
  border-bottom: 1px solid var(--border-color);
}

.terminal-bar-left {
  display: flex;
  align-items: center;
  gap: 8px;
}

.terminal-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--text-muted);
  opacity: 0.4;
}

.terminal-dot.is-live {
  background: var(--success-color);
  opacity: 1;
  animation: uc-pulse 1.2s ease-in-out infinite;
}

.terminal-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}

.terminal-live {
  font-size: 11px;
  font-weight: 600;
  color: var(--success-color);
}

.terminal-clear {
  border: none;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  cursor: pointer;
  padding: 2px 6px;
  border-radius: 5px;
  font-family: inherit;
}

.terminal-clear:hover {
  color: var(--text-color);
  background: rgba(128, 128, 128, 0.1);
}

.terminal-input :deep(textarea) {
  background: rgba(0, 0, 0, 0.32) !important;
  border-radius: 0 !important;
  border: none !important;
  box-shadow: none !important;
  color: rgba(203, 213, 225, 0.85) !important;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace !important;
  font-size: 11.5px !important;
  line-height: 1.65 !important;
  padding: 12px 14px !important;
  resize: none !important;
}

/* ── Light theme ── */
[data-theme="light"] .uc-aux-item {
  background: rgba(15, 23, 42, 0.018);
}

[data-theme="light"] .terminal-bar {
  background: rgba(15, 23, 42, 0.025);
}

[data-theme="light"] .terminal-input :deep(textarea) {
  background: rgba(15, 23, 42, 0.03) !important;
  color: #334155 !important;
}

@media (max-width: 640px) {
  .uc-topbar-desc {
    display: none;
  }
}
</style>
