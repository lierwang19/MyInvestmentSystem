<template>
  <div class="broker-page">
    <!-- ── 顶栏中间插槽：当前选中券商提示 ── -->
    <Teleport to="#header-center-slot" v-if="headerCenterReady">
      <div class="bm-topbar-info">
        <span v-if="selectedBroker" class="selected-pill">
          <span class="selected-dot"></span>
          已选券商：<strong>{{ selectedBroker.name }}</strong>
        </span>
        <span v-else class="bm-topbar-desc">点击表格行选择券商进行操作（双击快速编辑）</span>
      </div>
    </Teleport>

    <!-- ── 顶栏右上角插槽：选中行操作 + 全局操作统一上移 ── -->
    <Teleport to="#header-right-slot" v-if="headerRightReady">
      <div class="action-bar">
        <button
          type="button"
          class="action-btn"
          :disabled="!selectedBroker"
          :title="selectedBroker ? `编辑券商 ${selectedBroker.name}` : '请先在下方表格选中一家券商'"
          @click="selectedBroker && editBroker(selectedBroker)"
        >
          编辑
        </button>
        <button
          type="button"
          class="action-btn action-btn--danger"
          :disabled="!selectedBroker"
          :title="selectedBroker ? ((selectedBroker.account_count || 0) > 0 ? `有 ${selectedBroker.account_count} 个账户正在使用此券商，请先解绑` : `删除券商 ${selectedBroker.name}`) : '请先在下方表格选中一家券商'"
          @click="selectedBroker && deleteBroker(selectedBroker)"
        >
          删除
        </button>
        <span class="action-divider"></span>
        <button type="button" class="action-btn" :disabled="loading" @click="fetchBrokers">
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
        <button type="button" class="action-btn action-btn--primary" @click="showAddDialog">
          + 新增券商
        </button>
      </div>
    </Teleport>

    <!-- 兜底：脱离 App.vue 单独挂载时展示操作栏 -->
    <div v-if="!headerRightReady" class="dc-header">
      <span v-if="selectedBroker" class="selected-pill">
        <span class="selected-dot"></span>
        已选券商：<strong>{{ selectedBroker.name }}</strong>
      </span>
      <span v-else class="dc-subtitle">点击表格行选择券商进行操作</span>
      <div class="action-bar">
        <button type="button" class="action-btn" :disabled="!selectedBroker" @click="selectedBroker && editBroker(selectedBroker)">
          编辑
        </button>
        <button type="button" class="action-btn action-btn--danger" :disabled="!selectedBroker" @click="selectedBroker && deleteBroker(selectedBroker)">
          删除
        </button>
        <span class="action-divider"></span>
        <button type="button" class="action-btn" :disabled="loading" @click="fetchBrokers">
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
        <button type="button" class="action-btn action-btn--primary" @click="showAddDialog">
          + 新增券商
        </button>
      </div>
    </div>

    <!-- 概览 KPI 卡片（参照「数据总览」3 列卡片模板） -->
    <div class="dcs-grid-3" v-if="brokers.length > 0">
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">已配置券商</span>
          <span class="dcs-pill" :class="usedBrokerCount > 0 ? 'pill-ok' : 'pill-neutral'">
            {{ usedBrokerCount }} 家在用
          </span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ brokers.length }}
          <small>家券商</small>
        </div>
        <div class="dcs-kpi-meta">
          <span>使用中 <strong>{{ usedBrokerCount }}</strong> 家</span>
          <span> · 闲置 <strong>{{ brokers.length - usedBrokerCount }}</strong> 家</span>
        </div>
        <p class="dcs-kpi-foot">用于交易佣金、印花税与过户费自动核算。</p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">已关联账户</span>
          <span class="dcs-pill" :class="totalLinkedAccounts > 0 ? 'pill-info' : 'pill-warn'">
            {{ totalLinkedAccounts > 0 ? '已绑定' : '待绑定' }}
          </span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ totalLinkedAccounts }}
          <small>个账户</small>
        </div>
        <div class="dcs-kpi-meta">
          <span>覆盖 <strong>{{ usedBrokerCount }}/{{ brokers.length }}</strong> 家券商</span>
        </div>
        <p class="dcs-kpi-foot">已有账户关联的券商受保护，需先解绑后再删除。</p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">最低佣金费率</span>
          <span class="dcs-pill pill-info">{{ lowestCommissionBroker || '—' }}</span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ lowestCommissionPct }}%
          <small>{{ lowestCommissionMinFee }}</small>
        </div>
        <div class="dcs-kpi-meta">
          <span>10万卖出估算 <strong class="mono">¥{{ lowestSellFeeEstimate }}</strong></span>
        </div>
        <p class="dcs-kpi-foot">按沪市 10 万元单笔卖出估算（佣金 + 印花税 + 过户费）。</p>
      </article>
    </div>

    <!-- 券商费率明细表（参照「数据总览」面板卡片） -->
    <div class="dcs-panel">
      <div class="dcs-panel-head">
        <span class="dcs-panel-title">券商费率明细</span>
        <span class="dcs-panel-sub">共 {{ brokers.length }} 家券商 · 单击选中，双击快速编辑</span>
      </div>
      <el-table
        :data="brokers"
        v-loading="loading"
        row-key="id"
        highlight-current-row
        :current-row-key="selectedBroker?.id"
        class="broker-table"
        style="width: 100%"
        size="small"
        @current-change="onSelectBroker"
        @row-dblclick="editBroker"
      >
        <el-table-column prop="name" label="券商名称" min-width="160">
          <template #default="{ row }">
            <span class="broker-name">{{ row.name }}</span>
          </template>
        </el-table-column>
        <el-table-column label="关联账户" width="120" align="center">
          <template #default="{ row }">
            <span v-if="(row.account_count || 0) > 0" class="usage-pill is-used">
              {{ row.account_count }} 个账户
            </span>
            <span v-else class="usage-pill is-idle">未使用</span>
          </template>
        </el-table-column>
        <el-table-column label="佣金费率" width="130" align="right">
          <template #default="{ row }">
            <span class="mono-val">{{ (row.commission_rate * 100).toFixed(3) }}<span class="mono-unit">%</span></span>
          </template>
        </el-table-column>
        <el-table-column label="最低佣金" width="120" align="right">
          <template #default="{ row }">
            <span class="mono-val">¥{{ Number(row.min_commission || 0).toFixed(2) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="印花税" width="115" align="right">
          <template #default="{ row }">
            <span class="mono-val">{{ (row.stamp_tax_rate * 100).toFixed(3) }}<span class="mono-unit">%</span></span>
          </template>
        </el-table-column>
        <el-table-column label="过户费" width="120" align="right">
          <template #default="{ row }">
            <span class="mono-val">{{ (row.transfer_fee_rate * 100).toFixed(4) }}<span class="mono-unit">%</span></span>
          </template>
        </el-table-column>
        <el-table-column label="10万卖出估算" min-width="135" align="right">
          <template #default="{ row }">
            <span class="mono-val text-muted" title="按沪市 10 万元单笔卖出估算：max(佣金, 最低佣金) + 印花税 + 过户费">
              ¥{{ estimateSellFee(row, 100000) }}
            </span>
          </template>
        </el-table-column>
        <template #empty>
          <EmptyState
            title="暂无券商"
            desc="添加券商信息后，可在账户管理中关联使用"
            action-label="新增券商"
            @action="showAddDialog"
          />
        </template>
      </el-table>
    </div>

    <!-- 新增/编辑券商弹窗 -->
    <el-dialog
      v-model="dialogVisible"
      width="520px"
      align-center
      class="sys-modal"
      :close-on-click-modal="false"
    >
      <template #header>
        <div class="sys-modal-head">
          <div class="sys-modal-title">{{ isEditing ? '编辑券商' : '新增券商' }}</div>
          <div class="sys-modal-sub">
            {{ isEditing ? '修改券商名称或交易费率参数，将应用于后续交易核算' : '配置券商交易费率参数，创建后可在账户管理中绑定使用' }}
          </div>
        </div>
      </template>

      <el-form :model="form" label-position="top" class="sys-modal-form">
        <el-form-item label="券商名称" required>
          <el-input v-model="form.name" placeholder="如：平安证券 / 华林证券" />
        </el-form-item>

        <div class="sys-modal-section-label">交易费率参数</div>

        <div class="sys-modal-grid-2">
          <el-form-item label="佣金费率 (%)">
            <el-input-number
              v-model="form.commission_rate_pct"
              :precision="4"
              :step="0.001"
              :min="0"
              :max="1"
              style="width: 100%"
            />
            <div class="sys-modal-hint">万三填 0.03，万一填 0.01</div>
          </el-form-item>

          <el-form-item label="最低佣金 (¥)">
            <el-input-number
              v-model="form.min_commission"
              :precision="2"
              :step="1"
              :min="0"
              style="width: 100%"
            />
            <div class="sys-modal-hint">通常 5 元，免五填 0</div>
          </el-form-item>
        </div>

        <div class="sys-modal-grid-2">
          <el-form-item label="印花税 (%)">
            <el-input-number
              v-model="form.stamp_tax_pct"
              :precision="3"
              :step="0.01"
              :min="0"
              :max="1"
              style="width: 100%"
            />
            <div class="sys-modal-hint">仅卖出收取（现行 0.05%）</div>
          </el-form-item>

          <el-form-item label="过户费 (%)">
            <el-input-number
              v-model="form.transfer_fee_pct"
              :precision="4"
              :step="0.0005"
              :min="0"
              :max="0.1"
              style="width: 100%"
            />
            <div class="sys-modal-hint">双向收取（现行 0.001%）</div>
          </el-form-item>
        </div>

        <div class="sys-modal-preview">
          <div class="sys-modal-preview-head">
            <span>费率试算预览（按沪市单笔 ¥100,000）</span>
          </div>
          <div class="sys-modal-preview-grid">
            <div class="sys-modal-preview-item">
              <span class="sys-modal-preview-label">买入估算（佣金 + 过户费）</span>
              <span class="sys-modal-preview-val">¥{{ previewBuyFee }}</span>
            </div>
            <div class="sys-modal-preview-item">
              <span class="sys-modal-preview-label">卖出估算（佣金 + 印花税 + 过户费）</span>
              <span class="sys-modal-preview-val">¥{{ previewSellFee }}</span>
            </div>
          </div>
        </div>
      </el-form>

      <template #footer>
        <div class="sys-modal-footer">
          <button type="button" class="sys-modal-btn" @click="dialogVisible = false">取消</button>
          <button type="button" class="sys-modal-btn sys-modal-btn--primary" :disabled="saving" @click="saveBroker">
            {{ saving ? '保存中…' : (isEditing ? '保存修改' : '添加券商') }}
          </button>
        </div>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import api from '../api'
import { ElMessage, ElMessageBox } from 'element-plus'
import EmptyState from '../components/EmptyState.vue'

const headerCenterReady = ref(false)
const headerRightReady = ref(false)

const brokers = ref<any[]>([])
const selectedBroker = ref<any>(null)
const loading = ref(false)
const saving = ref(false)
const dialogVisible = ref(false)
const isEditing = ref(false)

const onSelectBroker = (row: any) => {
  if (row) selectedBroker.value = row
}
const form = ref({
  id: null as number | null,
  name: '',
  commission_rate_pct: 0.025,
  min_commission: 5.0,
  stamp_tax_pct: 0.05,
  transfer_fee_pct: 0.001,
})

const previewBuyFee = computed(() => {
  const amount = 100000
  const comm = Math.max(amount * (Number(form.value.commission_rate_pct || 0) / 100), Number(form.value.min_commission || 0))
  const transfer = amount * (Number(form.value.transfer_fee_pct || 0) / 100)
  return (comm + transfer).toFixed(2)
})

const previewSellFee = computed(() => {
  const amount = 100000
  const comm = Math.max(amount * (Number(form.value.commission_rate_pct || 0) / 100), Number(form.value.min_commission || 0))
  const stamp = amount * (Number(form.value.stamp_tax_pct || 0) / 100)
  const transfer = amount * (Number(form.value.transfer_fee_pct || 0) / 100)
  return (comm + stamp + transfer).toFixed(2)
})

const totalLinkedAccounts = computed(() =>
  brokers.value.reduce((sum: number, b: any) => sum + Number(b.account_count || 0), 0),
)
const usedBrokerCount = computed(() =>
  brokers.value.filter((b: any) => Number(b.account_count || 0) > 0).length,
)
const lowestCommissionEntry = computed(() => {
  if (!brokers.value.length) return null
  return brokers.value.reduce((best: any, cur: any) =>
    Number(cur.commission_rate ?? Infinity) < Number(best.commission_rate ?? Infinity) ? cur : best,
  )
})
const lowestCommissionPct = computed(() => {
  const best = lowestCommissionEntry.value
  return best ? (Number(best.commission_rate || 0) * 100).toFixed(3) : '—'
})
const lowestCommissionBroker = computed(() => lowestCommissionEntry.value?.name || '')
const lowestCommissionMinFee = computed(() => {
  const best = lowestCommissionEntry.value
  if (!best) return ''
  const minFee = Number(best.min_commission || 0)
  return minFee <= 0 ? '免最低佣金' : `最低 ¥${minFee.toFixed(2)}`
})
const lowestSellFeeEstimate = computed(() => {
  const best = lowestCommissionEntry.value
  return best ? estimateSellFee(best, 100000) : '—'
})

const estimateSellFee = (broker: any, amount: number) => {
  const comm = Math.max(amount * Number(broker.commission_rate || 0), Number(broker.min_commission || 0))
  const stamp = amount * Number(broker.stamp_tax_rate || 0)
  const transfer = amount * Number(broker.transfer_fee_rate || 0)
  return (comm + stamp + transfer).toFixed(2)
}

const fetchBrokers = async () => {
  loading.value = true
  try {
    const res = await api.get('/api/brokers')
    if (res.data.status === 'success') {
      brokers.value = res.data.data
      const prevId = selectedBroker.value?.id
      selectedBroker.value =
        brokers.value.find((b: any) => b.id === prevId) || brokers.value[0] || null
    }
  } catch (e) {
    console.error(e)
    ElMessage.error('获取券商列表失败')
  } finally {
    loading.value = false
  }
}

const showAddDialog = () => {
  isEditing.value = false
  form.value = {
    id: null,
    name: '',
    commission_rate_pct: 0.025,
    min_commission: 5.0,
    stamp_tax_pct: 0.05,
    transfer_fee_pct: 0.001,
  }
  dialogVisible.value = true
}

const editBroker = (broker: any) => {
  isEditing.value = true
  form.value = {
    id: broker.id,
    name: broker.name,
    commission_rate_pct: Number((broker.commission_rate * 100).toFixed(6)),
    min_commission: broker.min_commission,
    stamp_tax_pct: Number((broker.stamp_tax_rate * 100).toFixed(6)),
    transfer_fee_pct: Number((broker.transfer_fee_rate * 100).toFixed(6)),
  }
  dialogVisible.value = true
}

const saveBroker = async () => {
  if (!form.value.name.trim()) {
    ElMessage.warning('请填写券商名称')
    return
  }

  const payload = {
    name: form.value.name.trim(),
    commission_rate: form.value.commission_rate_pct / 100,
    min_commission: form.value.min_commission,
    stamp_tax_rate: form.value.stamp_tax_pct / 100,
    transfer_fee_rate: form.value.transfer_fee_pct / 100,
  }

  saving.value = true
  try {
    if (isEditing.value && form.value.id) {
      await api.put(`/api/brokers/${form.value.id}`, payload)
      ElMessage.success('券商信息已更新')
    } else {
      await api.post('/api/brokers', payload)
      ElMessage.success('券商添加成功')
    }
    dialogVisible.value = false
    fetchBrokers()
  } catch (e: any) {
    console.error(e)
    ElMessage.error(e.response?.data?.detail || '保存失败')
  } finally {
    saving.value = false
  }
}

const deleteBroker = async (broker: any) => {
  try {
    await ElMessageBox.confirm(
      `确定要删除券商 "${broker.name}" 吗？如有账户正在使用此券商将无法删除。`,
      '确认删除',
      {
        confirmButtonText: '删除',
        cancelButtonText: '取消',
        type: 'warning',
      },
    )

    await api.delete(`/api/brokers/${broker.id}`)
    ElMessage.success('券商已删除')
    fetchBrokers()
  } catch (e: any) {
    if (e !== 'cancel' && e !== 'close') {
      console.error(e)
      ElMessage.error(e.response?.data?.detail || '删除失败')
    }
  }
}

onMounted(() => {
  headerCenterReady.value = !!document.getElementById('header-center-slot')
  headerRightReady.value = !!document.getElementById('header-right-slot')
  fetchBrokers()
})
</script>

<style scoped>
.broker-page {
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

/* ── Topbar & Action Bar（对齐全站） ── */
.bm-topbar-info {
  display: inline-flex;
  align-items: center;
  min-width: 0;
}
.selected-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 10px;
  border-radius: 999px;
  background: rgba(10, 132, 255, 0.10);
  border: 1px solid rgba(10, 132, 255, 0.22);
  font-size: 12px;
  color: var(--text-secondary);
  white-space: nowrap;
}
.selected-pill strong {
  color: var(--text-color);
  font-weight: 600;
}
.selected-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--primary-color);
  flex-shrink: 0;
}
.bm-topbar-desc {
  font-size: 12px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.action-divider {
  width: 1px;
  height: 18px;
  background: var(--border-color);
  flex-shrink: 0;
}
.action-btn--danger {
  background: rgba(255, 69, 58, 0.10);
  border-color: rgba(255, 69, 58, 0.24);
  color: var(--danger-color);
}
.action-btn--danger:hover:not(:disabled) {
  background: rgba(255, 69, 58, 0.18);
  border-color: rgba(255, 69, 58, 0.38);
  color: var(--danger-color);
}
[data-theme="light"] .action-btn--danger {
  background: rgba(255, 59, 48, 0.08);
  border-color: rgba(255, 59, 48, 0.24);
  color: var(--danger-color);
}
.broker-table :deep(.el-table__body tr) {
  cursor: pointer;
}
.dc-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}
.dc-subtitle {
  font-size: 12px;
  color: var(--text-muted);
}
.action-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.action-btn {
  padding: 5px 12px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.10);
  color: var(--text-color);
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.4;
  cursor: pointer;
  font-family: inherit;
  transition: all 0.15s ease;
  white-space: nowrap;
}
.action-btn:hover:not(:disabled) {
  background: rgba(255, 255, 255, 0.10);
  border-color: rgba(255, 255, 255, 0.18);
  transform: translateY(-1px);
}
.action-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
  transform: none;
}
.action-btn--primary {
  background: var(--primary-color);
  border-color: transparent;
  color: #fff;
  font-weight: 600;
}
.action-btn--primary:hover:not(:disabled) {
  background: var(--primary-hover, var(--primary-color));
  box-shadow: 0 3px 10px var(--primary-glow, rgba(37, 99, 235, 0.3));
}
[data-theme="light"] .action-btn {
  background: rgba(0, 0, 0, 0.04);
  border-color: rgba(0, 0, 0, 0.10);
}
[data-theme="light"] .action-btn:hover:not(:disabled) {
  background: rgba(0, 0, 0, 0.08);
  border-color: rgba(0, 0, 0, 0.18);
}
[data-theme="light"] .action-btn--primary {
  background: var(--primary-color);
  border-color: transparent;
  color: #fff;
}

/* ── KPI Cards & Panel（参照「数据总览」DataCenterSources 模板） ── */
.mono {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

.dcs-grid-3 {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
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

.pill-info {
  color: var(--primary-color);
  background: rgba(10, 132, 255, 0.12);
}

.pill-neutral {
  color: var(--text-secondary);
  background: rgba(128, 128, 128, 0.12);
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

.dcs-kpi-foot {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-muted);
}

/* ── Panel（参照「数据总览」.dcs-panel） ── */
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

/* ── Table（表头样式由全局 style.css 统一控制） ── */
.broker-table :deep(.el-table__row) {
  font-size: 13px;
}

.broker-name {
  font-weight: 600;
  color: var(--text-color);
}

.usage-pill {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
}
.usage-pill.is-used {
  color: var(--primary-color);
  background: rgba(10, 132, 255, 0.12);
}
.usage-pill.is-idle {
  color: var(--text-muted);
  background: rgba(128, 128, 128, 0.12);
}

.mono-val {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  font-size: 12.5px;
  color: var(--text-color);
}
.text-muted { color: var(--text-muted); }

.mono-unit {
  color: var(--text-muted);
  font-size: 11px;
  margin-left: 1px;
}

/* ── Row Actions ── */
.row-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.row-btn {
  padding: 3px 8px;
  border-radius: 6px;
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid var(--border-color);
  color: var(--text-secondary);
  font-size: 12px;
  font-family: inherit;
  cursor: pointer;
  transition: all 0.15s ease;
}
.row-btn:hover {
  color: var(--text-color);
  background: rgba(255, 255, 255, 0.10);
}
[data-theme="light"] .row-btn {
  background: rgba(0, 0, 0, 0.03);
}
[data-theme="light"] .row-btn:hover {
  background: rgba(0, 0, 0, 0.07);
}
.row-btn--danger {
  color: var(--danger-color);
  border-color: rgba(255, 69, 58, 0.25);
  background: rgba(255, 69, 58, 0.08);
}
.row-btn--danger:hover {
  background: rgba(255, 69, 58, 0.16);
  border-color: rgba(255, 69, 58, 0.4);
  color: var(--danger-color);
}

/* ── Form ── */
.broker-form {
  padding: 6px 0;
}

.form-hint {
  margin-left: 10px;
  font-size: 11.5px;
  color: var(--text-muted);
}

.dialog-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

@media (max-width: 1100px) {
  .bm-topbar-desc { display: none; }
}

@media (max-width: 960px) {
  .dcs-grid-3 { grid-template-columns: 1fr; }
}
</style>
