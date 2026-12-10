<template>
  <section class="settings-section fx-panel" v-loading="loading">
    <div class="fx-head">
      <div>
        <h3>港股通汇率（上交所官方）</h3>
        <p class="fx-sub">
          用于普通港币柜台（0xxxx.HK）市值折算与历史回放，盘后自动同步；人民币双柜台（8xxxx.HK）原生人民币结算，系数恒为 1.0。
        </p>
      </div>
      <el-button type="primary" plain size="small" :loading="syncing" @click="handleSync">
        {{ syncing ? '同步中…' : '立即同步上交所汇率' }}
      </el-button>
    </div>

    <div class="fx-grid">
      <div class="fx-item">
        <span class="fx-label">当前生效折算汇率</span>
        <strong class="fx-val mono">{{ status ? status.effective_rate.toFixed(5) : '—' }}</strong>
        <span class="fx-meta">
          {{ status?.source === 'sse' ? '来源：上交所港股通' : '尚未同步（使用默认兜底）' }}
          <template v-if="status?.total_days"> · 已存档 {{ status.total_days }} 个交易日</template>
        </span>
      </div>

      <div class="fx-item">
        <span class="fx-label">最新结算汇兑比率</span>
        <strong class="fx-val mono">
          <template v-if="status?.latest_settle">
            买 {{ status.latest_settle.buy?.toFixed(5) ?? '—' }} / 卖 {{ status.latest_settle.sell?.toFixed(5) ?? '—' }}
          </template>
          <template v-else>—</template>
        </strong>
        <span class="fx-meta">
          适用日期：{{ formatDate(status?.latest_settle?.trade_date) }}
        </span>
      </div>

      <div class="fx-item">
        <span class="fx-label">最新盘前参考汇率</span>
        <strong class="fx-val mono">
          <template v-if="status?.latest_ref">
            买 {{ status.latest_ref.buy?.toFixed(4) ?? '—' }} / 卖 {{ status.latest_ref.sell?.toFixed(4) ?? '—' }}
          </template>
          <template v-else>—</template>
        </strong>
        <span class="fx-meta">
          适用日期：{{ formatDate(status?.latest_ref?.trade_date) }}
        </span>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { ref, onMounted } from 'vue'
import { ElMessage } from 'element-plus'
import { userMessage } from '../../api'
import { settingsService, type FxRatesStatus } from '../../services/settings'

const loading = ref(false)
const syncing = ref(false)
const status = ref<FxRatesStatus | null>(null)

const formatDate = (raw?: string | null) => {
  if (!raw) return '—'
  if (raw.length === 8) return `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6, 8)}`
  return raw
}

const load = async () => {
  loading.value = true
  try {
    const res = await settingsService.getFxRatesStatus()
    if (res.data?.status === 'success') {
      status.value = res.data.data
    }
  } catch {
    // 静默降级
  } finally {
    loading.value = false
  }
}

const handleSync = async () => {
  syncing.value = true
  try {
    const res = await settingsService.syncFxRates()
    if (res.data?.status === 'success') {
      status.value = res.data.data
      ElMessage.success(res.data.message || '上交所港股通汇率已同步')
    }
  } catch (e: any) {
    ElMessage.error('同步失败: ' + userMessage(e, '请稍后重试'))
  } finally {
    syncing.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.fx-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 14px;
}
.fx-head h3 {
  margin: 0 0 4px;
}
.fx-sub {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
}
.fx-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}
.fx-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.025);
}
[data-theme="light"] .fx-item {
  background: rgba(15, 23, 42, 0.025);
}
.fx-label {
  font-size: 11.5px;
  color: var(--text-secondary);
}
.fx-val {
  font-size: 15px;
  color: var(--text-color);
}
.fx-meta {
  font-size: 11.5px;
  color: var(--text-muted);
}
.mono {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}
@media (max-width: 860px) {
  .fx-grid {
    grid-template-columns: 1fr;
  }
}
</style>
