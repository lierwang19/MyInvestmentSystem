<template>
  <div class="capital-flows">
    <!-- 汇总卡片 -->
    <div class="summary-cards">
      <div class="summary-card deposit">
        <div class="card-label">累计转入</div>
        <div class="card-value">¥{{ fmt(summary.totalDeposit) }}</div>
      </div>
      <div class="summary-card withdraw">
        <div class="card-label">累计转出</div>
        <div class="card-value">¥{{ fmt(summary.totalWithdraw) }}</div>
      </div>
      <div class="summary-card net">
        <div class="card-label">净投入</div>
        <div class="card-value">¥{{ fmt(summary.netInvested) }}</div>
      </div>
      <div class="summary-card repo">
        <div class="card-label">逆回购收益</div>
        <div class="card-value" :class="{ 'is-neg': repoSummary.total_net_profit < 0 }">
          {{ repoSummary.total_net_profit >= 0 ? '+' : '-' }}¥{{ fmt(Math.abs(repoSummary.total_net_profit)) }}
        </div>
        <div class="card-sub">
          已结算 {{ repoSummary.closed_count }} 笔<template v-if="repoSummary.open_count > 0"> · 待到期 {{ repoSummary.open_count }} 笔 ¥{{ fmt(repoSummary.open_principal) }}</template><template v-if="repoSummary.pending_buy_count > 0"> · 待补买入 {{ repoSummary.pending_buy_count }} 笔</template>
        </div>
      </div>
      <div class="summary-card fee">
        <div class="card-label">账户费用</div>
        <div class="card-value">
          {{ summary.totalFee > 0 ? '-' : '' }}¥{{ fmt(summary.totalFee) }}
        </div>
        <div class="card-sub">
          港股通组合费等 {{ summary.feeCount }} 笔
        </div>
      </div>
    </div>

    <!-- Filter tabs + 操作按钮 -->
    <div class="flows-toolbar">
      <div class="seg-tabs">
        <button
          v-for="t in flowTabs"
          :key="t.key"
          :class="['seg-tab', { active: activeFlowTab === t.key }]"
          @click="activeFlowTab = t.key"
        >
          {{ t.label }}
        </button>
      </div>

      <div class="toolbar-actions">
        <template v-if="!deleteMode">
          <el-tooltip
            v-if="hasLoadedFlows"
            :content="latestFlowTooltip"
            placement="bottom"
            effect="light"
          >
            <span class="latest-record-badge" :class="{ 'is-empty': !latestFlowInfo }">
              <span class="latest-record-badge__label">最近流水</span>
              <span class="latest-record-badge__date">{{ latestFlowInfo?.date || '暂无' }}</span>
            </span>
          </el-tooltip>
          <el-button type="primary" class="go-entry-btn" @click="goToImportFlow">去账单录入</el-button>
          <el-button
            class="delete-mode-btn"
            :disabled="activeListCount === 0"
            @click="enterDeleteMode"
          >删除记录</el-button>
        </template>
        <template v-else>
          <el-button size="small" @click="toggleSelectAll">
            {{ isAllSelected ? '取消全选' : '全选' }}
          </el-button>
          <el-button
            type="danger"
            size="small"
            :disabled="selectedIds.length === 0"
            :loading="deleting"
            @click="confirmBatchDelete"
          >
            确认删除{{ selectedIds.length > 0 ? ` (${selectedIds.length})` : '' }}
          </el-button>
          <el-button size="small" :disabled="deleting" @click="exitDeleteMode">取消</el-button>
        </template>
      </div>
    </div>

    <!-- 3 分列流水网格 -->
    <div class="flows-body" v-loading="loading">
      <div v-if="activeFlowTab === 'REPO' && repoTrades.length > 0" class="flows-grid">
        <div
          v-for="row in repoTrades"
          :key="'repo-' + row.id"
          class="flow-card"
          :class="{
            'is-delete-mode': deleteMode,
            'is-selected': deleteMode && selectedIdSet.has(row.id),
          }"
          @click="deleteMode && toggleSelect(row.id)"
        >
          <div class="flow-card-main">
            <div class="flow-card-left">
              <span
                v-if="deleteMode"
                class="flow-checkbox"
                :class="{ checked: selectedIdSet.has(row.id) }"
                aria-hidden="true"
              >
                <span v-if="selectedIdSet.has(row.id)">✓</span>
              </span>
              <span class="flow-date">{{ formatRepoDates(row) }}</span>
              <span class="flow-type-tag" :class="repoStatusTagClass(row.status)">
                {{ repoStatusLabel(row.status) }}
              </span>
              <span class="repo-name">{{ row.name || row.ts_code }}</span>
            </div>
            <span
              class="flow-amount"
              :class="row.status === 'CLOSED' ? (row.net_profit >= 0 ? 'flow-in' : 'flow-out') : 'repo-pending-amt'"
            >
              {{ row.status === 'CLOSED' ? `${row.net_profit >= 0 ? '+' : '-'}¥${fmt(Math.abs(row.net_profit))}` : '待配对' }}
            </span>
          </div>
          <div class="flow-remarks">
            {{ row.ts_code }} · 本金 ¥{{ fmt(row.principal) }} · 利率 {{ Number(row.rate || 0).toFixed(3) }}%<template v-if="row.buy_fee > 0"> · 费用 ¥{{ fmt(row.buy_fee) }}</template>
          </div>
        </div>
      </div>

      <div v-else-if="activeFlowTab === 'REPO' && !loading" class="flows-empty">
        <el-empty description="暂无逆回购记录" />
      </div>

      <div v-else-if="filteredFlows.length > 0" class="flows-grid">
        <div
          v-for="row in filteredFlows"
          :key="row.id"
          class="flow-card"
          :class="{
            'is-delete-mode': deleteMode,
            'is-selected': deleteMode && selectedIdSet.has(row.id),
          }"
          @click="deleteMode && toggleSelect(row.id)"
        >
          <div class="flow-card-main">
            <div class="flow-card-left">
              <span
                v-if="deleteMode"
                class="flow-checkbox"
                :class="{ checked: selectedIdSet.has(row.id) }"
                aria-hidden="true"
              >
                <span v-if="selectedIdSet.has(row.id)">✓</span>
              </span>
              <span class="flow-date">{{ row.date }}</span>
              <span
                class="flow-type-tag"
                :class="row.flow_type === 'DEPOSIT' ? 'tag-in' : row.flow_type === 'FEE' ? 'tag-fee' : 'tag-out'"
              >
                {{ row.flow_type === 'DEPOSIT' ? '转入' : row.flow_type === 'FEE' ? '费用' : '转出' }}
              </span>
            </div>
            <span
              class="flow-amount"
              :class="row.flow_type === 'DEPOSIT' ? 'flow-in' : 'flow-out'"
            >
              {{ row.flow_type === 'DEPOSIT' ? '+' : '-' }}¥{{ fmt(row.amount) }}
            </span>
          </div>
          <div v-if="row.remarks" class="flow-remarks" :title="row.remarks">
            {{ row.remarks }}
          </div>
        </div>
      </div>

      <div v-else-if="!loading" class="flows-empty">
        <el-empty :description="activeFlowTab === 'FEE' ? '暂无账户费用记录' : '暂无资金流水记录'" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, getCurrentInstance, onMounted, onActivated, onDeactivated, watch } from 'vue'

defineOptions({ name: 'CapitalFlows' })
import { ElMessage, ElMessageBox } from 'element-plus'
import { storeToRefs } from 'pinia'
import api from '../api'
import { useAccountStore } from '../stores/account'
import { notifyHoldingsChanged, getAccountRevision } from '../services/holdings'

const router = getCurrentInstance()?.appContext.config.globalProperties.$router as { push?: (loc: any) => any } | undefined
const store = useAccountStore()
const { currentAccountId } = storeToRefs(store)
const loading = ref(false)
const deleting = ref(false)
const deleteMode = ref(false)
const selectedIds = ref<number[]>([])
const flows = ref<any[]>([])
const repoTrades = ref<any[]>([])
const emptyRepoSummary = () => ({
  total_net_profit: 0,
  closed_count: 0,
  open_count: 0,
  open_principal: 0,
  pending_buy_count: 0,
})
const repoSummary = ref(emptyRepoSummary())
const hasLoadedFlows = ref(false)
const activeFlowTab = ref('all')

const goToImportFlow = () => {
  router?.push?.({ path: '/data-center/import-flow', query: { tab: 'manual', sub: 'capital' } })
}

const flowTabs = [
  { key: 'all',      label: '全部' },
  { key: 'DEPOSIT',  label: '转入' },
  { key: 'WITHDRAW', label: '转出' },
  { key: 'REPO',     label: '逆回购收益' },
  { key: 'FEE',      label: '账户费用' },
]

const filteredFlows = computed(() =>
  activeFlowTab.value === 'all'
    ? flows.value.filter(f => f.flow_type === 'DEPOSIT' || f.flow_type === 'WITHDRAW')
    : flows.value.filter(f => f.flow_type === activeFlowTab.value)
)

const activeList = computed(() =>
  activeFlowTab.value === 'REPO' ? repoTrades.value : filteredFlows.value
)
const activeListCount = computed(() => activeList.value.length)

const selectedIdSet = computed(() => new Set(selectedIds.value))

const isAllSelected = computed(() =>
  activeList.value.length > 0 && activeList.value.every(f => selectedIdSet.value.has(f.id))
)

const summary = computed(() => {
  const totalDeposit = flows.value
    .filter(f => f.flow_type === 'DEPOSIT')
    .reduce((s, f) => s + f.amount, 0)
  const totalWithdraw = flows.value
    .filter(f => f.flow_type === 'WITHDRAW')
    .reduce((s, f) => s + f.amount, 0)
  const feeFlows = flows.value.filter(f => f.flow_type === 'FEE')
  const totalFee = feeFlows.reduce((s, f) => s + f.amount, 0)
  return {
    totalDeposit,
    totalWithdraw,
    netInvested: totalDeposit - totalWithdraw,
    totalFee,
    feeCount: feeFlows.length,
  }
})

const fmt = (n: number) => n.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

// 最近一笔资金流水（基于当前账户全量流水，不受转入/转出筛选 Tab 影响）
const latestFlowInfo = computed(() => {
  let best: { date: string; flow_type: string; amount: number; created_at: string; id: number } | null = null
  for (const item of flows.value) {
    const d = String(item?.date || '').trim().slice(0, 10)
    if (!d) continue
    const ts = String(item?.created_at || '').trim()
    const id = Number(item?.id || 0)
    if (
      !best ||
      d > best.date ||
      (d === best.date && (ts > best.created_at || (ts === best.created_at && id > best.id)))
    ) {
      best = {
        date: d,
        flow_type: String(item.flow_type || ''),
        amount: Number(item.amount || 0),
        created_at: ts,
        id,
      }
    }
  }
  return best
})

const latestFlowTooltip = computed(() => {
  const info = latestFlowInfo.value
  if (!info) return '当前账户暂无资金流水记录'
  const typeLabel = info.flow_type === 'DEPOSIT' ? '转入' : info.flow_type === 'FEE' ? '费用' : '转出'
  return `最近一笔资金流水：${info.date} ${typeLabel} ¥${fmt(info.amount)}`
})

const enterDeleteMode = () => {
  if (loading.value || deleting.value) return
  selectedIds.value = []
  deleteMode.value = true
}

const exitDeleteMode = () => {
  deleteMode.value = false
  selectedIds.value = []
}

const toggleSelect = (id: number) => {
  if (selectedIdSet.value.has(id)) {
    selectedIds.value = selectedIds.value.filter(item => item !== id)
  } else {
    selectedIds.value = [...selectedIds.value, id]
  }
}

const formatRepoDates = (row: any) => {
  if (row.buy_date && row.return_date) {
    return `${row.buy_date} → ${row.return_date}`
  }
  return row.buy_date || row.return_date || ''
}

const repoStatusLabel = (status: string) => {
  if (status === 'CLOSED') return '已结算'
  if (status === 'OPEN') return '待到期'
  return '待补买入'
}

const repoStatusTagClass = (status: string) => {
  if (status === 'CLOSED') return 'tag-in'
  if (status === 'OPEN') return 'tag-open'
  return 'tag-pending-buy'
}

const toggleSelectAll = () => {
  if (isAllSelected.value) {
    selectedIds.value = []
  } else {
    selectedIds.value = activeList.value.map(f => f.id)
  }
}

// 递增请求序号：快速切换账户或跨页导入流水后，旧请求不能覆盖新版本数据
let flowsReqId = 0
let flowsReqAccId = ''
let flowsReqRev = -1
let lastLoadedAccountId = ''
let lastLoadedRev = -1
const flowsStatus = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')

const fetchFlows = async () => {
  const reqId = ++flowsReqId
  const accountId = currentAccountId.value || ''
  const reqRev = getAccountRevision(accountId)
  if (!accountId) {
    flowsReqAccId = ''
    flowsReqRev = reqRev
    flows.value = []
    repoTrades.value = []
    repoSummary.value = emptyRepoSummary()
    hasLoadedFlows.value = false
    loading.value = false
    flowsStatus.value = 'ready'
    lastLoadedAccountId = ''
    lastLoadedRev = reqRev
    return
  }
  flowsReqAccId = accountId
  flowsReqRev = reqRev
  loading.value = true
  flowsStatus.value = 'loading'
  try {
    const res = await api.get(`/api/accounts-db/${encodeURIComponent(accountId)}/capital-flows`)
    if (reqId !== flowsReqId || accountId !== (currentAccountId.value || '')) return
    if (getAccountRevision(accountId) !== reqRev) {
      if (isRouteActive.value) {
        await fetchFlows()
      } else {
        flowsStatus.value = 'idle'
      }
      return
    }
    flows.value = res.data.data || []
    repoTrades.value = res.data.repo_trades || []
    repoSummary.value = res.data.repo_summary || emptyRepoSummary()
    hasLoadedFlows.value = true
    lastLoadedAccountId = accountId
    lastLoadedRev = reqRev
    flowsStatus.value = 'ready'
  } catch (e) {
    if (reqId !== flowsReqId) return
    flowsStatus.value = 'error'
    ElMessage.error('加载资金流水失败')
  } finally {
    if (reqId === flowsReqId) loading.value = false
  }
}

const confirmBatchDelete = async () => {
  if (loading.value || deleting.value) return
  const accountId = currentAccountId.value
  const ids = [...selectedIds.value]
  if (ids.length === 0 || !accountId) return
  const deletingRepo = activeFlowTab.value === 'REPO'
  try {
    await ElMessageBox.confirm(
      `确认删除选中的 ${ids.length} 条${deletingRepo ? '逆回购' : '资金流水'}记录？`,
      '批量删除确认',
      {
        type: 'warning',
        confirmButtonText: '确认删除',
        cancelButtonText: '取消',
      }
    )
  } catch {
    return
  }
  if (accountId !== currentAccountId.value || deleting.value) return

  deleting.value = true
  let successCount = 0
  let failCount = 0
  try {
    for (const id of ids) {
      try {
        await api.delete(deletingRepo ? `/api/repo-trades/${id}` : `/api/capital-flows/${id}`)
        successCount++
      } catch {
        failCount++
      }
    }
    if (failCount === 0) {
      ElMessage.success(`已删除 ${successCount} 条记录`)
    } else if (successCount > 0) {
      ElMessage.warning(`成功删除 ${successCount} 条，失败 ${failCount} 条`)
    } else {
      ElMessage.error('删除失败')
    }
    if (successCount > 0) {
      notifyHoldingsChanged(accountId)
    }
    exitDeleteMode()
    if (accountId === currentAccountId.value) {
      await fetchFlows()
    }
    await store.fetchAccounts()
  } finally {
    deleting.value = false
  }
}

// 切换筛选标签清空已选，避免误删不可见记录
watch(activeFlowTab, () => {
  selectedIds.value = []
  deleteMode.value = false
})

onMounted(() => fetchFlows())
const isRouteActive = ref(true)
let accountDirty = false

watch(currentAccountId, () => {
  flowsReqId++
  flowsReqAccId = ''
  flowsReqRev = -1
  lastLoadedAccountId = ''
  lastLoadedRev = -1
  loading.value = false
  flowsStatus.value = 'idle'
  exitDeleteMode()
  flows.value = []
  repoTrades.value = []
  repoSummary.value = emptyRepoSummary()
  hasLoadedFlows.value = false
  if (!isRouteActive.value) {
    accountDirty = true
    return
  }
  accountDirty = false
  fetchFlows()
}, { flush: 'sync' })

onActivated(() => {
  isRouteActive.value = true
  const accId = currentAccountId.value || ''
  const curRev = getAccountRevision(accId)
  const inFlightMatches = flowsStatus.value === 'loading' && flowsReqAccId === accId && flowsReqRev === curRev
  if (!inFlightMatches && (accountDirty || accId !== lastLoadedAccountId || curRev !== lastLoadedRev || flowsStatus.value !== 'ready')) {
    accountDirty = false
    fetchFlows()
  }
})

onDeactivated(() => {
  isRouteActive.value = false
})
</script>

<style scoped>
.capital-flows {
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

/* ── Summary Cards ── */
.summary-cards {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 12px;
}

.summary-card {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  box-shadow: var(--glass-shadow);
  padding: 16px 20px;
  backdrop-filter: var(--glass-filter);
  -webkit-backdrop-filter: var(--glass-filter);
}

.card-label {
  font-size: 11px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  color: var(--text-secondary);
  margin-bottom: 8px;
}

.card-value {
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.02em;
  font-family: 'SF Mono', 'Menlo', ui-monospace, monospace;
}

.card-sub {
  margin-top: 6px;
  font-size: 11.5px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.deposit .card-value { color: var(--danger-color); }
.withdraw .card-value { color: var(--success-color); }
.net .card-value { color: var(--text-color); }
.repo .card-value { color: var(--danger-color); }
.repo .card-value.is-neg { color: var(--success-color); }
.fee .card-value { color: #f59e0b; }

/* ── Toolbar ── */
.flows-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px 8ch;
}

.flows-toolbar .seg-tabs {
  margin-bottom: 0;
}

.toolbar-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.delete-mode-btn {
  border-radius: 980px;
}

/* ── 3-Column Flows Grid ── */
.flows-body {
  min-height: 120px;
}

.flows-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px 12px;
}

.flow-card {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 11px;
  padding: 12px 14px;
  box-shadow: var(--glass-shadow);
  display: flex;
  flex-direction: column;
  gap: 6px;
  transition: border-color 0.15s ease, background 0.15s ease, transform 0.15s ease;
}

.flow-card:hover {
  background: var(--card-bg-hover);
}

.flow-card.is-delete-mode {
  cursor: pointer;
  user-select: none;
}

.flow-card.is-delete-mode:hover {
  border-color: rgba(255, 69, 58, 0.35);
}

.flow-card.is-selected {
  border-color: var(--danger-color);
  background: rgba(255, 69, 58, 0.07);
}

.flow-card-main {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.flow-card-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.flow-checkbox {
  width: 16px;
  height: 16px;
  border-radius: 4px;
  border: 1.5px solid var(--text-muted);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 11px;
  font-weight: 700;
  color: #fff;
  flex-shrink: 0;
  transition: all 0.14s ease;
}

.flow-checkbox.checked {
  background: var(--danger-color);
  border-color: var(--danger-color);
}

.flow-date {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
  color: var(--text-secondary);
  white-space: nowrap;
}

.flow-type-tag {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 7px;
  border-radius: 5px;
  white-space: nowrap;
}

.flow-type-tag.tag-in {
  background: rgba(255, 69, 58, 0.12);
  color: var(--danger-color);
}

.flow-type-tag.tag-out {
  background: rgba(48, 209, 88, 0.12);
  color: var(--success-color);
}

.flow-type-tag.tag-fee {
  background: rgba(255, 159, 10, 0.14);
  color: #f59e0b;
}

.flow-type-tag.tag-open {
  background: rgba(10, 132, 255, 0.14);
  color: #3898ff;
}

.flow-type-tag.tag-pending-buy {
  background: rgba(255, 159, 10, 0.14);
  color: #f59e0b;
}

.repo-name {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-color);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.repo-pending-amt {
  color: var(--text-muted);
  font-weight: 500;
}

.flow-amount {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 14px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.flow-in { color: var(--danger-color); }
.flow-out { color: var(--success-color); }

.flow-remarks {
  font-size: 12px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  padding-top: 2px;
  border-top: 1px dashed var(--border-color);
}

.flows-empty {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  padding: 24px 0;
}

/* ── Light theme ── */
[data-theme="light"] .flow-card.is-selected {
  background: rgba(220, 38, 38, 0.05);
}

/* ── Responsive ── */
@media (max-width: 1100px) {
  .summary-cards,
  .flows-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 700px) {
  .summary-cards,
  .flows-grid {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
