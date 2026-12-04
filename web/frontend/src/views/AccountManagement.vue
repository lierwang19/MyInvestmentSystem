<template>
  <div class="account-page">
    <!-- ── 顶栏中间插槽：当前选中账户提示 ── -->
    <Teleport to="#header-center-slot" v-if="headerCenterReady">
      <div class="am-topbar-info">
        <span v-if="selectedRow" class="selected-pill">
          <span class="selected-dot"></span>
          已选账户：<strong>{{ selectedRow.name }}</strong>
        </span>
        <span v-else class="am-topbar-desc">点击表格行选择账户进行操作（双击快速编辑）</span>
      </div>
    </Teleport>

    <!-- ── 顶栏右上角插槽：选中行操作 + 全局操作统一上移 ── -->
    <Teleport to="#header-right-slot" v-if="headerRightReady">
      <div class="action-bar">
        <button
          type="button"
          class="action-btn"
          :disabled="!selectedRow"
          :title="selectedRow ? `查看 ${selectedRow.name} 资金流水` : '请先在下方表格选中一个账户'"
          @click="selectedRow && showCapitalFlows(selectedRow)"
        >
          资金流水
        </button>
        <button
          type="button"
          class="action-btn"
          :disabled="!selectedRow"
          :title="selectedRow ? `编辑账户 ${selectedRow.name}` : '请先在下方表格选中一个账户'"
          @click="selectedRow && editAccount(selectedRow)"
        >
          编辑
        </button>
        <button
          type="button"
          class="action-btn action-btn--danger"
          :disabled="!selectedRow"
          :title="selectedRow ? `删除账户 ${selectedRow.name}` : '请先在下方表格选中一个账户'"
          @click="selectedRow && deleteAccount(selectedRow)"
        >
          删除
        </button>
        <span class="action-divider"></span>
        <button type="button" class="action-btn" :disabled="loading" @click="fetchAccounts">
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
        <button type="button" class="action-btn action-btn--primary" @click="showAddDialog">
          + 新增账户
        </button>
      </div>
    </Teleport>

    <!-- 兜底：脱离 App.vue 单独挂载时展示操作栏 -->
    <div v-if="!headerRightReady" class="dc-header">
      <span v-if="selectedRow" class="selected-pill">
        <span class="selected-dot"></span>
        已选账户：<strong>{{ selectedRow.name }}</strong>
      </span>
      <span v-else class="dc-subtitle">点击表格行选择账户进行操作</span>
      <div class="action-bar">
        <button type="button" class="action-btn" :disabled="!selectedRow" @click="selectedRow && showCapitalFlows(selectedRow)">
          资金流水
        </button>
        <button type="button" class="action-btn" :disabled="!selectedRow" @click="selectedRow && editAccount(selectedRow)">
          编辑
        </button>
        <button type="button" class="action-btn action-btn--danger" :disabled="!selectedRow" @click="selectedRow && deleteAccount(selectedRow)">
          删除
        </button>
        <span class="action-divider"></span>
        <button type="button" class="action-btn" :disabled="loading" @click="fetchAccounts">
          {{ loading ? '刷新中…' : '刷新' }}
        </button>
        <button type="button" class="action-btn action-btn--primary" @click="showAddDialog">
          + 新增账户
        </button>
      </div>
    </div>

    <!-- 汇总 KPI 卡片（参照「数据总览」3 列卡片模板） -->
    <div class="dcs-grid-3" v-if="accounts.length > 0">
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">总资产规模</span>
          <span class="dcs-pill pill-info">共 {{ accounts.length }} 个账户</span>
        </div>
        <div class="dcs-kpi-primary mono">
          ¥{{ fmtMoney(totalAssets) }}
          <small class="mono">整体仓位 {{ totalPositionPct }}%</small>
        </div>
        <div class="dcs-kpi-meta">
          <span>净投入 <strong class="mono">¥{{ fmtMoney(totalNetInvested) }}</strong></span>
        </div>
        <p class="dcs-kpi-foot">跨账户合并总资产，包含持仓市值与可用资金。</p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">持仓与现金</span>
          <span class="dcs-pill pill-neutral">现金占比 {{ totalCashPct }}%</span>
        </div>
        <div class="dcs-kpi-primary mono">
          ¥{{ fmtMoney(totalHoldingsValue) }}
          <small>持仓市值</small>
        </div>
        <div class="dcs-kpi-meta">
          <span>可用资金 <strong class="mono">¥{{ fmtMoney(totalCash) }}</strong></span>
        </div>
        <p class="dcs-kpi-foot">仓位占比 {{ totalPositionPct }}% · 现金占比 {{ totalCashPct }}%。</p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">累计总盈亏</span>
          <span class="dcs-pill" :class="totalProfit >= 0 ? 'pill-pos' : 'pill-neg'">
            {{ Number(totalProfitRatio) >= 0 ? '+' : '' }}{{ totalProfitRatio }}%
          </span>
        </div>
        <div class="dcs-kpi-primary mono" :class="totalProfit >= 0 ? 'pnl-pos' : 'pnl-neg'">
          {{ totalProfit >= 0 ? '+' : '−' }}¥{{ fmtMoney(Math.abs(totalProfit)) }}
          <small class="mono" :class="Number(totalProfitRatio) >= 0 ? 'pnl-pos' : 'pnl-neg'">累计收益率 {{ Number(totalProfitRatio) >= 0 ? '+' : '' }}{{ totalProfitRatio }}%</small>
        </div>
        <div class="dcs-kpi-meta">
          <span>盈利 <strong>{{ profitAccountCount }}</strong> 个</span>
          <span> · 亏损 <strong>{{ lossAccountCount }}</strong> 个</span>
        </div>
        <p class="dcs-kpi-foot">按总资产减累计净投入核算（含已实现与浮动盈亏）。</p>
      </article>
    </div>

    <!-- 账户明细表（参照「数据总览」面板卡片） -->
    <div class="dcs-panel">
      <div class="dcs-panel-head">
        <span class="dcs-panel-title">账户明细</span>
        <span class="dcs-panel-sub">共 {{ accounts.length }} 个账户 · 单击选中，双击快速编辑</span>
      </div>
      <el-table
        :data="accounts"
        v-loading="loading"
        row-key="id"
        highlight-current-row
        :current-row-key="selectedRow?.id"
        class="account-table"
        style="width: 100%"
        size="small"
        @current-change="onSelectRow"
        @row-dblclick="editAccount"
      >
        <el-table-column prop="name" label="账户" min-width="120">
          <template #default="{ row }">
            <div class="acc-name-cell">
              <span class="acc-name">{{ row.name }}</span>
              <span v-if="row.remarks" class="acc-remarks" :title="row.remarks">{{ row.remarks }}</span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="关联券商" min-width="115">
          <template #default="{ row }">
            <span v-if="row.broker_name" class="broker-pill">{{ row.broker_name }}</span>
            <span v-else class="text-muted">未设置</span>
          </template>
        </el-table-column>
        <el-table-column label="净投入" min-width="135" align="right">
          <template #default="{ row }">
            <span class="mono-val">¥{{ fmtMoney(row.net_invested) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="持仓市值" min-width="135" align="right">
          <template #default="{ row }">
            <span class="mono-val">¥{{ fmtMoney(row.holdings_value) }}</span>
          </template>
        </el-table-column>
        <el-table-column label="可用资金" min-width="145" align="right">
          <template #default="{ row }">
            <div class="cash-cell">
              <span class="mono-val">¥{{ fmtMoney(row.cash_balance) }}</span>
              <span v-if="Number(row.reserve_cash || 0) > 0" class="reserve-sub mono-val" title="场外备用金（仅用于仓位与行业占比计算，不计入账面盈亏）">
                +备用 ¥{{ fmtMoney(row.reserve_cash) }}
              </span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="总资产" min-width="150" align="right">
          <template #default="{ row }">
            <div class="cash-cell">
              <span class="mono-val bold">¥{{ fmtMoney(row.total_assets) }}</span>
              <span v-if="Number(row.reserve_cash || 0) > 0" class="reserve-sub mono-val" title="计仓总资金 = 账面总资产 + 场外备用金">
                计仓 ¥{{ fmtMoney(row.effective_total_assets) }}
              </span>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="仓位" width="96" align="right">
          <template #default="{ row }">
            <span
              class="mono-val"
              :title="Number(row.reserve_cash || 0) > 0 ? `计仓仓位 ${calcPositionPct(row)}%（账面仓位 ${calcBookPositionPct(row)}%）` : `当前仓位 ${calcPositionPct(row)}%`"
            >{{ calcPositionPct(row) }}%</span>
          </template>
        </el-table-column>
        <el-table-column label="盈亏" min-width="180" align="right">
          <template #default="{ row }">
            <div class="pnl-cell">
              <span class="mono-val" :class="row.profit >= 0 ? 'pnl-pos' : 'pnl-neg'">
                {{ row.profit >= 0 ? '+' : '−' }}¥{{ fmtMoney(Math.abs(row.profit || 0)) }}
              </span>
              <span class="ratio-badge" :class="row.profit >= 0 ? 'pnl-pos' : 'pnl-neg'">
                {{ Number(row.profit_ratio) >= 0 ? '+' : '' }}{{ row.profit_ratio }}%
              </span>
            </div>
          </template>
        </el-table-column>
        <template #empty>
          <EmptyState
            title="暂无账户"
            desc="创建账户后可进行持仓管理和交易记录"
            action-label="新增账户"
            @action="showAddDialog"
          />
        </template>
      </el-table>
    </div>

    <!-- 新增/编辑账户弹窗 -->
    <el-dialog
      v-model="dialogVisible"
      width="480px"
      align-center
      class="sys-modal"
      :close-on-click-modal="false"
    >
      <template #header>
        <div class="sys-modal-head">
          <div class="sys-modal-title">{{ isEditing ? '编辑账户' : '新增账户' }}</div>
          <div class="sys-modal-sub">
            {{ isEditing ? '更新账户名称、关联券商或可用现金余额' : '创建独立证券账户并绑定券商费率，用于持仓与盈亏核算' }}
          </div>
        </div>
      </template>

      <div v-if="conflictState" class="am-conflict-banner">
        <div class="am-conflict-title">{{ conflictState.message }}</div>
        <div class="am-conflict-meta">
          当前服务端基线：可用资金 ¥{{ fmtMoney(conflictState.serverCash) }} · 场外备用金 ¥{{ fmtMoney(conflictState.serverReserve) }}（您的修改草稿已保留）
        </div>
        <div class="am-conflict-actions">
          <button type="button" class="sys-modal-btn" @click="adoptServerBaseline">采用服务端值</button>
          <button type="button" class="sys-modal-btn sys-modal-btn--primary" :disabled="saving" @click="saveAccount">按新基线重新保存</button>
        </div>
      </div>

      <el-form :model="form" :disabled="saving" label-position="top" class="sys-modal-form">
        <div class="sys-modal-grid-2">
          <el-form-item label="账户名称" required>
            <el-input v-model="form.name" placeholder="如：A-01 / 主力账户" @update:model-value="markFieldDirty('name')" />
          </el-form-item>
          <el-form-item label="关联券商" required>
            <el-select v-model="form.broker_id" placeholder="请选择券商" clearable style="width: 100%" @change="markFieldDirty('broker_id')">
              <el-option
                v-for="broker in brokers"
                :key="broker.id"
                :label="broker.name"
                :value="broker.id"
              />
            </el-select>
          </el-form-item>
        </div>

        <div v-if="selectedFormBroker" class="sys-modal-broker-bar">
          <span>{{ selectedFormBroker.name }}费率</span>
          <span>
            佣金 <strong>{{ (Number(selectedFormBroker.commission_rate || 0) * 100).toFixed(3) }}%</strong>
            · 最低 <strong>¥{{ Number(selectedFormBroker.min_commission || 0).toFixed(2) }}</strong>
            · 印花税 <strong>{{ (Number(selectedFormBroker.stamp_tax_rate || 0) * 100).toFixed(3) }}%</strong>
          </span>
        </div>

        <el-form-item label="可用资金 (¥)" v-if="isEditing">
          <el-input-number v-model="form.cash_balance" :min="0" :precision="2" :controls="false" style="width: 100%" @update:model-value="markFieldDirty('cash_balance')" />
          <div class="sys-modal-hint">从券商 App 查看当前可用余额后手动同步录入</div>
        </el-form-item>

        <el-form-item label="场外备用金 (¥)">
          <el-input-number v-model="form.reserve_cash" :min="0" :precision="2" :controls="false" style="width: 100%" @update:model-value="markFieldDirty('reserve_cash')" />
          <div class="sys-modal-hint">拟投入股市但暂未转入券商的资金；不影响账面盈亏与流水，仅用于仓位、行业占比与操作建议计算</div>
        </el-form-item>

        <el-form-item label="备注">
          <el-input v-model="form.remarks" type="textarea" :rows="2" placeholder="选填，记录账户用途或策略分类" @update:model-value="markFieldDirty('remarks')" />
        </el-form-item>
      </el-form>

      <template #footer>
        <div class="sys-modal-footer">
          <button type="button" class="sys-modal-btn" @click="dialogVisible = false">取消</button>
          <button type="button" class="sys-modal-btn sys-modal-btn--primary" :disabled="saving" @click="saveAccount">
            {{ saving ? '保存中…' : (isEditing ? '保存修改' : '创建账户') }}
          </button>
        </div>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import api from '../api'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useAccountStore } from '../stores/account'
import { notifyHoldingsChanged } from '../services/holdings'
import EmptyState from '../components/EmptyState.vue'

const headerCenterReady = ref(false)
const headerRightReady = ref(false)

const router = useRouter()
const accountStore = useAccountStore()
const accounts = ref<any[]>([])
const brokers = ref<any[]>([])
const loading = ref(false)
let editDialogSession = 0
const activeDialogSession = ref(0)
const savingSession = ref<number | null>(null)
const saving = computed(() => savingSession.value === activeDialogSession.value)

const fmtMoney = (n?: number | null) =>
  Number(n || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

const calcPositionPct = (row: any) => {
  const total = Number(row?.effective_total_assets ?? row?.total_assets ?? 0)
  if (total <= 0) return '0.0'
  return ((Number(row?.holdings_value || 0) / total) * 100).toFixed(1)
}

const calcBookPositionPct = (row: any) => {
  const total = Number(row?.total_assets || 0)
  if (total <= 0) return '0.0'
  return ((Number(row?.holdings_value || 0) / total) * 100).toFixed(1)
}

// Cross-account totals
const totalNetInvested = computed(() => accounts.value.reduce((s: number, a: any) => s + (a.net_invested || 0), 0))
const totalHoldingsValue = computed(() => accounts.value.reduce((s: number, a: any) => s + (a.holdings_value || 0), 0))
const totalCash = computed(() => accounts.value.reduce((s: number, a: any) => s + (a.cash_balance || 0), 0))
const totalReserveCash = computed(() => accounts.value.reduce((s: number, a: any) => s + Number(a.reserve_cash || 0), 0))
const totalAssets = computed(() => accounts.value.reduce((s: number, a: any) => s + (a.total_assets || 0), 0))
const totalEffectiveAssets = computed(() => totalAssets.value + totalReserveCash.value)
const totalProfit = computed(() => accounts.value.reduce((s: number, a: any) => s + (a.profit || 0), 0))
const totalProfitRatio = computed(() => {
  if (totalNetInvested.value <= 0) return '0.00'
  return ((totalProfit.value / totalNetInvested.value) * 100).toFixed(2)
})
const totalPositionPct = computed(() => {
  if (totalEffectiveAssets.value <= 0) return '0.0'
  return ((totalHoldingsValue.value / totalEffectiveAssets.value) * 100).toFixed(1)
})
const totalCashPct = computed(() => {
  if (totalEffectiveAssets.value <= 0) return '0.0'
  return (((totalCash.value + totalReserveCash.value) / totalEffectiveAssets.value) * 100).toFixed(1)
})
const profitAccountCount = computed(() => accounts.value.filter((a: any) => Number(a.profit || 0) >= 0).length)
const lossAccountCount = computed(() => accounts.value.filter((a: any) => Number(a.profit || 0) < 0).length)

const dialogVisible = ref(false)
const isEditing = ref(false)
const selectedRow = ref<any>(null)

const onSelectRow = (row: any) => {
  if (row) selectedRow.value = row
}

const form = ref({
  id: null as string | null,
  name: '',
  broker_id: null as number | null,
  remarks: '',
  cash_balance: 0,
  reserve_cash: 0,
})

const selectedFormBroker = computed(() =>
  brokers.value.find((b: any) => b.id === form.value.broker_id) || null,
)

let localFetchSeq = 0

const fetchAccounts = async (): Promise<boolean> => {
  const seq = ++localFetchSeq
  loading.value = true
  try {
    const res = await api.get('/api/accounts-db')
    if (seq !== localFetchSeq) return false
    if (res.data.status === 'success') {
      accounts.value = res.data.data
      const prevId = selectedRow.value?.id
      selectedRow.value =
        accounts.value.find((a: any) => a.id === prevId) || accounts.value[0] || null
      accountStore.fetchAccounts()
      return true
    }
    return false
  } catch (e) {
    if (seq === localFetchSeq) console.error(e)
    return false
  } finally {
    if (seq === localFetchSeq) loading.value = false
  }
}

const fetchBrokers = async () => {
  try {
    const res = await api.get('/api/brokers')
    if (res.data.status === 'success') {
      brokers.value = res.data.data
    }
  } catch (e) {
    console.error(e)
  }
}

const editSnapshot = ref<{ name: string; broker_id: number | null; remarks: string; cash_balance: number; reserve_cash: number } | null>(null)
const dirtyFields = ref<{ name: boolean; broker_id: boolean; remarks: boolean; cash_balance: boolean; reserve_cash: boolean }>({
  name: false,
  broker_id: false,
  remarks: false,
  cash_balance: false,
  reserve_cash: false,
})
const conflictState = ref<{
  message: string
  serverName: string
  serverBrokerId: number | null
  serverRemarks: string
  serverCash: number
  serverReserve: number
} | null>(null)

function resetDirtyFields() {
  dirtyFields.value = { name: false, broker_id: false, remarks: false, cash_balance: false, reserve_cash: false }
}

function syncFieldDirty(field: 'name' | 'broker_id' | 'remarks' | 'cash_balance' | 'reserve_cash') {
  if (!isEditing.value) return
  const snap = editSnapshot.value
  if (!snap) {
    dirtyFields.value[field] = true
    return
  }
  if (field === 'name') dirtyFields.value.name = form.value.name.trim() !== snap.name.trim()
  else if (field === 'broker_id') dirtyFields.value.broker_id = form.value.broker_id !== snap.broker_id
  else if (field === 'remarks') dirtyFields.value.remarks = form.value.remarks !== snap.remarks
  else if (field === 'cash_balance') dirtyFields.value.cash_balance = Math.abs(Number(form.value.cash_balance ?? 0) - snap.cash_balance) > 0.0001
  else if (field === 'reserve_cash') dirtyFields.value.reserve_cash = Math.abs(Number(form.value.reserve_cash ?? 0) - snap.reserve_cash) > 0.0001
}

function markFieldDirty(field: 'name' | 'broker_id' | 'remarks' | 'cash_balance' | 'reserve_cash') {
  syncFieldDirty(field)
}

const adoptServerBaseline = () => {
  if (!conflictState.value) return
  form.value.name = conflictState.value.serverName
  form.value.broker_id = conflictState.value.serverBrokerId
  form.value.remarks = conflictState.value.serverRemarks
  form.value.cash_balance = conflictState.value.serverCash
  form.value.reserve_cash = conflictState.value.serverReserve
  resetDirtyFields()
  editSnapshot.value = {
    name: conflictState.value.serverName,
    broker_id: conflictState.value.serverBrokerId,
    remarks: conflictState.value.serverRemarks,
    cash_balance: conflictState.value.serverCash,
    reserve_cash: conflictState.value.serverReserve,
  }
  conflictState.value = null
}

const showAddDialog = () => {
  editDialogSession++
  activeDialogSession.value = editDialogSession
  isEditing.value = false
  editSnapshot.value = null
  resetDirtyFields()
  conflictState.value = null
  form.value = { id: null, name: '', broker_id: null, remarks: '', cash_balance: 0, reserve_cash: 0 }
  dialogVisible.value = true
}

const editAccount = (account: any) => {
  editDialogSession++
  activeDialogSession.value = editDialogSession
  isEditing.value = true
  conflictState.value = null
  resetDirtyFields()
  const cashVal = Number(account.cash_balance || 0)
  const reserveVal = Number(account.reserve_cash || 0)
  editSnapshot.value = {
    name: account.name || '',
    broker_id: account.broker_id ?? null,
    remarks: account.remarks || '',
    cash_balance: cashVal,
    reserve_cash: reserveVal,
  }
  form.value = {
    id: account.id,
    name: account.name,
    broker_id: account.broker_id,
    remarks: account.remarks || '',
    cash_balance: cashVal,
    reserve_cash: reserveVal,
  }
  dialogVisible.value = true
}

const extractErrMsg = (e: any, fallback: string) => {
  const detail = e?.response?.data?.detail
  if (typeof detail === 'string' && detail) return detail
  if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message
  return fallback
}

const saveAccount = async () => {
  if (saving.value) return
  if (!form.value.name.trim()) {
    ElMessage.warning('请填写账户名称')
    return
  }
  if (!form.value.broker_id) {
    ElMessage.warning('请选择关联券商！券商设置决定交易费率。')
    return
  }
  const submitSession = editDialogSession
  savingSession.value = submitSession
  conflictState.value = null
  const submitAccId = form.value.id
  try {
    if (isEditing.value && submitAccId) {
      const payload: Record<string, any> = {}
      const nextName = form.value.name.trim()
      const nextBrokerId = form.value.broker_id
      const nextRemarks = form.value.remarks
      const nextCash = Number(form.value.cash_balance ?? 0)
      const nextReserve = Number(form.value.reserve_cash ?? 0)
      const snap = editSnapshot.value
      // 始终以当前表单终值与弹窗基线快照对比，用户改后又改回原值的字段不视为已修改
      const nameEdited = !snap || nextName !== snap.name.trim()
      const brokerEdited = !snap || nextBrokerId !== snap.broker_id
      const remarksEdited = !snap || nextRemarks !== snap.remarks
      const cashEdited = !snap || Math.abs(nextCash - snap.cash_balance) > 0.0001
      const reserveEdited = !snap || Math.abs(nextReserve - snap.reserve_cash) > 0.0001
      dirtyFields.value = {
        name: nameEdited,
        broker_id: brokerEdited,
        remarks: remarksEdited,
        cash_balance: cashEdited,
        reserve_cash: reserveEdited,
      }
      // 已有账户仅提交用户实际修改的字段，并携带对应修改前基线做并发冲突保护（含显式 null）
      if (!snap || nameEdited) {
        payload.name = nextName
        if (snap) payload.expected_name = snap.name
      }
      if (!snap || brokerEdited) {
        payload.broker_id = nextBrokerId
        if (snap) payload.expected_broker_id = snap.broker_id
      }
      if (!snap || remarksEdited) {
        payload.remarks = nextRemarks
        if (snap) payload.expected_remarks = snap.remarks
      }
      if (!snap || cashEdited) {
        payload.cash_balance = nextCash
        if (snap) payload.expected_cash_balance = snap.cash_balance
      }
      if (!snap || reserveEdited) {
        payload.reserve_cash = nextReserve
        if (snap) payload.expected_reserve_cash = snap.reserve_cash
      }
      if (Object.keys(payload).length === 0) {
        dialogVisible.value = false
        return
      }
      await api.put(`/api/accounts-db/${encodeURIComponent(submitAccId)}`, payload)
      notifyHoldingsChanged(submitAccId)
      ElMessage.success('账户已更新')
    } else {
      await api.post('/api/accounts-db', {
        name: form.value.name.trim(),
        broker_id: form.value.broker_id,
        remarks: form.value.remarks,
        reserve_cash: form.value.reserve_cash ?? 0,
      })
      ElMessage.success('账户创建成功')
    }
    if (submitSession === editDialogSession) {
      dialogVisible.value = false
    }
    accountStore.invalidateFetch()
    await fetchAccounts()
  } catch (e: any) {
    if (e?.response?.status === 409 && isEditing.value && submitAccId) {
      const detail = e.response?.data?.detail
      const oldSnap = editSnapshot.value
      const preRefreshCashEdited = !oldSnap || (Math.abs(Number(form.value.cash_balance ?? 0) - oldSnap.cash_balance) > 0.0001)
      const preRefreshReserveEdited = !oldSnap || (Math.abs(Number(form.value.reserve_cash ?? 0) - oldSnap.reserve_cash) > 0.0001)
      const preRefreshNameEdited = !oldSnap || (form.value.name.trim() !== oldSnap.name.trim())
      const preRefreshBrokerEdited = !oldSnap || (form.value.broker_id !== (oldSnap.broker_id ?? null))
      const preRefreshRemarksEdited = !oldSnap || (form.value.remarks !== (oldSnap.remarks || ''))

      accountStore.invalidateFetch()
      const refreshedOk = await fetchAccounts()
      // 异步刷新返回后校验弹窗会话与目标账户是否仍一致，防止关闭或切换其他账户后跨账号污染表单
      if (!dialogVisible.value || submitSession !== editDialogSession || form.value.id !== submitAccId) {
        return
      }
      // 仅当本次列表刷新成功且包含目标账户时才采用列表值；否则严格使用 409 响应自带基线（不回退旧列表）
      const fresh = refreshedOk ? accounts.value.find((a: any) => a.id === submitAccId) : undefined
      const hasDetail = detail && typeof detail === 'object'
      const serverName = String(fresh ? fresh.name : (hasDetail && 'current_name' in detail ? detail.current_name : (oldSnap?.name ?? '')))
      const serverBrokerId = fresh ? (fresh.broker_id ?? null) : (hasDetail && 'current_broker_id' in detail ? (detail.current_broker_id ?? null) : (oldSnap?.broker_id ?? null))
      const serverRemarks = String(fresh ? (fresh.remarks ?? '') : (hasDetail && 'current_remarks' in detail ? (detail.current_remarks ?? '') : (oldSnap?.remarks ?? '')))
      const serverCash = Number(
        fresh ? fresh.cash_balance : (hasDetail && 'current_cash_balance' in detail ? detail.current_cash_balance : (oldSnap?.cash_balance ?? 0))
      )
      const serverReserve = Number(
        fresh ? fresh.reserve_cash : (hasDetail && 'current_reserve_cash' in detail ? detail.current_reserve_cash : (oldSnap?.reserve_cash ?? 0))
      )
      // 检查刷新等待期间（含单元测试中）当前表单终值相对旧基线是否有最终修改
      const curNameDirty = preRefreshNameEdited || !oldSnap || (form.value.name.trim() !== oldSnap.name.trim())
      const curBrokerDirty = preRefreshBrokerEdited || !oldSnap || (form.value.broker_id !== (oldSnap.broker_id ?? null))
      const curRemarksDirty = preRefreshRemarksEdited || !oldSnap || (form.value.remarks !== (oldSnap.remarks || ''))
      const curCashDirty = preRefreshCashEdited || !oldSnap || (Math.abs(Number(form.value.cash_balance ?? 0) - oldSnap.cash_balance) > 0.0001)
      const curReserveDirty = preRefreshReserveEdited || !oldSnap || (Math.abs(Number(form.value.reserve_cash ?? 0) - oldSnap.reserve_cash) > 0.0001)

      if (!curNameDirty) form.value.name = serverName
      if (!curBrokerDirty) form.value.broker_id = serverBrokerId
      if (!curRemarksDirty) form.value.remarks = serverRemarks
      if (!curCashDirty) form.value.cash_balance = serverCash
      if (!curReserveDirty) form.value.reserve_cash = serverReserve

      dirtyFields.value = {
        name: form.value.name.trim() !== serverName.trim(),
        broker_id: form.value.broker_id !== serverBrokerId,
        remarks: form.value.remarks !== serverRemarks,
        cash_balance: Math.abs(Number(form.value.cash_balance ?? 0) - serverCash) > 0.0001,
        reserve_cash: Math.abs(Number(form.value.reserve_cash ?? 0) - serverReserve) > 0.0001,
      }
      editSnapshot.value = {
        name: serverName,
        broker_id: serverBrokerId,
        remarks: serverRemarks,
        cash_balance: serverCash,
        reserve_cash: serverReserve,
      }
      conflictState.value = {
        message: extractErrMsg(e, '账户信息已被其他操作更新，请核对新基线后确认'),
        serverName,
        serverBrokerId,
        serverRemarks,
        serverCash,
        serverReserve,
      }
      ElMessage.warning(conflictState.value.message)
      return
    }
    ElMessage.error(extractErrMsg(e, '保存失败'))
  } finally {
    if (savingSession.value === submitSession) {
      savingSession.value = null
    }
  }
}

const deleteAccount = async (account: any) => {
  try {
    await ElMessageBox.confirm(`确定要删除账户 "${account.name}" 吗？`, '确认删除', { type: 'warning' })
    await api.delete(`/api/accounts-db/${encodeURIComponent(account.id)}`)
    ElMessage.success('账户已删除')
    accountStore.invalidateFetch()
    await fetchAccounts()
  } catch (e: any) {
    if (e !== 'cancel' && e !== 'close') {
      ElMessage.error(extractErrMsg(e, '删除失败'))
    }
  }
}

const showCapitalFlows = (account: any) => {
  if (!account?.id) return
  accountStore.switchAccount(account.id)
  router.push('/capital-flows')
}

onMounted(() => {
  headerCenterReady.value = !!document.getElementById('header-center-slot')
  headerRightReady.value = !!document.getElementById('header-right-slot')
  fetchAccounts()
  fetchBrokers()
})
</script>

<style scoped>
.account-page {
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

/* ── Topbar & Action Bar（对齐全站） ── */
.am-topbar-info {
  display: inline-flex;
  align-items: center;
  min-width: 0;
}
.am-conflict-banner {
  margin-bottom: 12px;
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid rgba(245, 158, 11, 0.45);
  background: rgba(245, 158, 11, 0.1);
}
.am-conflict-title {
  font-weight: 600;
  font-size: 13px;
  color: var(--warning-color, #d97706);
}
.am-conflict-meta {
  font-size: 12px;
  color: var(--text-secondary);
  margin-top: 4px;
}
.am-conflict-actions {
  display: flex;
  gap: 8px;
  margin-top: 8px;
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
.am-topbar-desc {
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
.account-table :deep(.el-table__body tr) {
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

.pill-info {
  color: var(--primary-color);
  background: rgba(10, 132, 255, 0.12);
}

.pill-neutral {
  color: var(--text-secondary);
  background: rgba(128, 128, 128, 0.12);
}

.pill-pos {
  color: var(--danger-color);
  background: rgba(255, 69, 58, 0.12);
}

.pill-neg {
  color: var(--success-color);
  background: rgba(48, 209, 88, 0.12);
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

.dcs-kpi-primary.pnl-pos {
  color: var(--danger-color);
}

.dcs-kpi-primary.pnl-neg {
  color: var(--success-color);
}

.dcs-kpi-primary small {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
}

.dcs-kpi-primary small.pnl-pos {
  color: var(--danger-color);
}

.dcs-kpi-primary small.pnl-neg {
  color: var(--success-color);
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
.account-table :deep(.el-table__row) {
  font-size: 13px;
}

.acc-name-cell {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.acc-name {
  font-weight: 600;
  color: var(--text-color);
}
.acc-remarks {
  font-size: 11px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 140px;
}

.broker-pill {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 5px;
  font-size: 11.5px;
  background: rgba(10, 132, 255, 0.10);
  color: var(--primary-color);
  font-weight: 500;
}

.mono-val {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  font-size: 12.5px;
}

.mono-val.bold {
  font-weight: 700;
}

.pnl-cell {
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  gap: 5px;
  flex-wrap: wrap;
}

.cash-cell {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: 1px;
  line-height: 1.3;
}

.reserve-sub {
  font-size: 11px;
  color: var(--primary-color);
  opacity: 0.85;
}

.ratio-badge {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  font-size: 11px;
  padding: 1px 5px;
  border-radius: 4px;
  background: rgba(255, 255, 255, 0.06);
}
[data-theme="light"] .ratio-badge {
  background: rgba(0, 0, 0, 0.045);
}

.text-muted { color: var(--text-muted); }

.dialog-footer {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}

.form-tip {
  font-size: 11px;
  color: var(--text-muted);
  margin-top: 4px;
}

@media (max-width: 1100px) {
  .am-topbar-desc { display: none; }
}

@media (max-width: 960px) {
  .dcs-grid-3 { grid-template-columns: 1fr; }
}
</style>
