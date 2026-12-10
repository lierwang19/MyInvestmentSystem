<template>
  <div class="archived-holdings">
    <div v-if="!currentAccountId" class="empty-tip">
      <el-alert title="请先选择账户" type="warning" show-icon />
    </div>

    <template v-else>
      <!-- 顶部 3 列汇总卡片 -->
      <div v-if="archivedData.length > 0" class="summary-cards">
        <div class="summary-card">
          <div class="card-label">已清仓股票</div>
          <div class="card-value-row">
            <span class="card-value">{{ archivedData.length }} <span class="card-unit">只</span></span>
            <span class="card-sub">盈利 {{ winCount }} · 胜率 {{ winRateText }}</span>
          </div>
        </div>
        <div class="summary-card">
          <div class="card-label">累计盈亏</div>
          <div class="card-value" :class="totalProfit >= 0 ? 'pnl-pos' : 'pnl-neg'">
            {{ totalProfit > 0 ? '+' : '' }}¥{{ fmtMoney(totalProfit) }}
          </div>
        </div>
        <div class="summary-card">
          <div class="card-label">累计分红</div>
          <div class="card-value">¥{{ fmtMoney(totalDividend) }}</div>
        </div>
      </div>

      <!-- 单行工具栏：筛选 + 搜索 + 操作 -->
      <div class="archived-toolbar">
        <div class="toolbar-left">
          <div class="seg-tabs">
            <button
              v-for="t in archivedTabs"
              :key="t.key"
              :class="['seg-tab', { active: activeArchivedTab === t.key }]"
              @click="activeArchivedTab = t.key"
            >
              {{ t.label }}
            </button>
          </div>

          <el-input
            v-model="archivedSearch"
            placeholder="搜索代码 / 名称 / 拼音..."
            clearable
            size="small"
            class="search-input"
          >
            <template #prefix><el-icon><Search /></el-icon></template>
          </el-input>

          <span v-if="archivedSearch || activeArchivedTab !== 'all'" class="search-count">
            {{ filteredArchived.length }} / {{ archivedData.length }} 只
          </span>
        </div>

        <div class="toolbar-actions">
          <template v-if="!manageMode">
            <el-tooltip
              v-if="hasLoadedArchived"
              :content="latestArchivedTooltip"
              placement="bottom"
              effect="light"
            >
              <span class="latest-record-badge" :class="{ 'is-empty': !latestArchivedInfo }">
                <span class="latest-record-badge__label">最近清仓</span>
                <span class="latest-record-badge__date">{{ latestArchivedInfo?.date || '暂无' }}</span>
              </span>
            </el-tooltip>
            <el-button
              type="primary"
              :disabled="!currentAccountId"
              @click="showManualEntryDialog"
            >
              手动录入
            </el-button>
            <el-button
              class="pill-btn"
              :disabled="filteredArchived.length === 0"
              @click="enterManageMode"
            >
              管理记录
            </el-button>
          </template>
          <template v-else>
            <el-button size="small" @click="toggleSelectAll">
              {{ isAllSelected ? '取消全选' : '全选' }}
            </el-button>
            <el-button
              type="primary"
              size="small"
              :disabled="selectedIds.length !== 1 || deleting || recalculating"
              @click="editSelected"
            >
              编辑
            </el-button>
            <el-button
              type="warning"
              size="small"
              :disabled="selectedIds.length !== 1 || deleting"
              :loading="recalculating"
              @click="confirmRecalculateSelected"
            >
              按流水重算
            </el-button>
            <el-button
              type="danger"
              size="small"
              :disabled="selectedIds.length === 0 || recalculating"
              :loading="deleting"
              @click="confirmBatchDelete"
            >
              删除{{ selectedIds.length > 0 ? ` (${selectedIds.length})` : '' }}
            </el-button>
            <el-button size="small" :disabled="deleting || recalculating" @click="exitManageMode">完成</el-button>
          </template>
        </div>
      </div>

      <!-- Loading State -->
      <div v-if="loading && archivedData.length === 0" class="loading-area">
        <el-skeleton :rows="5" animated />
      </div>

      <!-- Data Table -->
      <div v-else-if="archivedData.length > 0" class="ui-table-card archived-table-card" @wheel="handleTableWheel">
        <el-table
          ref="archivedTableRef"
          :data="sortedArchived"
          v-loading="loading"
          style="width: 100%"
          :row-class-name="getRowClass"
          border
          @header-dragend="syncTableScroll"
          @row-click="handleRowClick"
          @sort-change="handleSortChange"
        >
          <el-table-column v-if="manageMode" width="46" fixed="left" align="center">
            <template #default="scope">
              <span
                class="row-checkbox"
                :class="{ checked: selectedIdSet.has(scope.row.id) }"
                @click.stop="toggleSelect(scope.row.id)"
              >
                <span v-if="selectedIdSet.has(scope.row.id)">✓</span>
              </span>
            </template>
          </el-table-column>

          <el-table-column prop="ts_code" label="股票" width="164" fixed="left" sortable="custom">
            <template #default="scope">
              <div class="cell-stock">
                <div class="stock-name-line">
                  <button
                    type="button"
                    class="stock-link-btn"
                    :class="{ 'is-delisted-name': isDelistedStock(scope.row) }"
                    :title="stockClickTitle(scope.row)"
                    @click.stop="openDetail(scope.row)"
                  >
                    {{ scope.row.stock_name }}
                  </button>
                  <span
                    v-if="scope.row.delist_type === 'merger'"
                    class="delisted-badge delisted-badge--merger"
                    :title="scope.row.delist_note || '吸收合并退市'"
                  >合并退市</span>
                  <span
                    v-else-if="isDelistedStock(scope.row)"
                    class="delisted-badge"
                    :title="scope.row.delist_note || '该股票已退市'"
                  >已退市</span>
                </div>
                <button
                  type="button"
                  class="stock-link-btn stock-link-code"
                  :title="stockClickTitle(scope.row)"
                  @click.stop="openDetail(scope.row)"
                >
                  {{ scope.row.ts_code }}
                </button>
              </div>
            </template>
          </el-table-column>

          <el-table-column prop="total_buy_amount" label="累计买入" min-width="112" align="right" sortable="custom">
            <template #default="scope">
              <span class="mono-num">¥{{ fmtMoney(scope.row.total_buy_amount) }}</span>
            </template>
          </el-table-column>

          <el-table-column prop="total_sell_amount" label="累计卖出" min-width="112" align="right" sortable="custom">
            <template #default="scope">
              <span class="mono-num">¥{{ fmtMoney(scope.row.total_sell_amount) }}</span>
            </template>
          </el-table-column>

          <el-table-column prop="total_dividend" label="累计分红" min-width="96" align="right" sortable="custom">
            <template #default="scope">
              <span class="mono-num">¥{{ fmtMoney(scope.row.total_dividend) }}</span>
            </template>
          </el-table-column>

          <el-table-column prop="total_profit" label="最终盈亏" min-width="116" align="right" sortable="custom">
            <template #default="scope">
              <span class="mono-num pnl-bold" :class="scope.row.total_profit >= 0 ? 'pnl-pos' : 'pnl-neg'">
                {{ scope.row.total_profit > 0 ? '+' : '' }}¥{{ fmtMoney(scope.row.total_profit) }}
              </span>
            </template>
          </el-table-column>

          <el-table-column prop="profit_pct" label="盈亏比例" min-width="96" align="right" sortable="custom">
            <template #default="scope">
              <span class="mono-num pnl-bold" :class="scope.row.profit_pct >= 0 ? 'pnl-pos' : 'pnl-neg'">
                {{ scope.row.profit_pct > 0 ? '+' : '' }}{{ scope.row.profit_pct?.toFixed(2) }}%
              </span>
            </template>
          </el-table-column>

          <el-table-column prop="total_fees" label="交易费用" min-width="96" align="right" sortable="custom">
            <template #default="scope">
              <span class="mono-num text-muted">¥{{ scope.row.total_fees?.toFixed(2) }}</span>
            </template>
          </el-table-column>

          <el-table-column prop="first_buy_date" label="首次买入" width="112" align="center" sortable="custom">
            <template #default="scope">
              <span class="mono-date">{{ scope.row.first_buy_date || '—' }}</span>
            </template>
          </el-table-column>

          <el-table-column prop="last_sell_date" label="最后卖出" width="112" align="center" sortable="custom">
            <template #default="scope">
              <span class="mono-date">{{ scope.row.last_sell_date || '—' }}</span>
            </template>
          </el-table-column>

          <el-table-column prop="archived_at" label="归档时间" width="170" align="center" sortable="custom">
            <template #default="scope">
              <span class="mono-date text-muted">
                <!-- 后端存入的已是东八区本地时间字符串，不能再追加 Z 按 UTC 解析（会多加 8 小时） -->
                {{ scope.row.archived_at
                  ? new Date(scope.row.archived_at.replace(' ', 'T')).toLocaleString('zh-CN', { hour12: false })
                  : '—' }}
              </span>
            </template>
          </el-table-column>
        </el-table>

        <!-- 吸底水平滚动条 -->
        <div v-show="hasHorizontalOverflow" class="sticky-x-scrollbar" role="region" aria-label="已清仓归档水平滚动条">
          <button type="button" class="sticky-x-arrow" :disabled="tableScrollLeft <= 1" aria-label="向左滑动" @click="scrollTableHorizontally(-320)">‹</button>
          <div ref="stickyScrollbarRef" class="sticky-x-track" @scroll="onStickyScroll">
            <div class="sticky-x-spacer" :style="{ width: spacerWidth + 'px' }"></div>
          </div>
          <button type="button" class="sticky-x-arrow" :disabled="tableScrollLeft >= tableMaxScrollLeft - 1" aria-label="向右滑动" @click="scrollTableHorizontally(320)">›</button>
        </div>
      </div>

      <!-- Empty State -->
      <EmptyState
        v-else
        title="暂无已清仓股票"
        desc="当股票全部卖出后，记录将自动归档到这里"
        action-label="手动录入"
        @action="showManualEntryDialog"
      />
    </template>

    <!-- Manual Entry / Edit Dialog -->
    <el-dialog
      v-model="manualEntryDialogVisible"
      :title="isEditMode ? '编辑已清仓记录' : '手动录入已清仓股票'"
      width="600px"
    >
      <el-form label-width="100px">
        <el-form-item label="股票代码" required>
          <div style="display: flex; gap: 10px;">
            <el-input
              v-model="manualEntryForm.ts_code"
              placeholder="例如：600519.SH"
              style="flex: 1"
              @blur="lookupArchivedStockName"
            />
            <el-button @click="lookupArchivedStockName" :loading="lookingUpStock">查询</el-button>
          </div>
        </el-form-item>
        <el-form-item label="股票名称" required>
          <el-input v-model="manualEntryForm.stock_name" placeholder="输入代码后自动查询" />
        </el-form-item>
        <el-divider>交易数据</el-divider>
        <el-form-item label="累计买入">
          <el-input-number v-model="manualEntryForm.total_buy_amount" :precision="2" :step="1000" :min="0" style="width: 100%" />
        </el-form-item>
        <el-form-item label="累计卖出">
          <el-input-number v-model="manualEntryForm.total_sell_amount" :precision="2" :step="1000" :min="0" style="width: 100%" />
        </el-form-item>
        <el-form-item label="累计分红">
          <el-input-number v-model="manualEntryForm.total_dividend" :precision="2" :step="100" :min="0" style="width: 100%" />
        </el-form-item>
        <el-form-item label="交易费用">
          <el-input-number v-model="manualEntryForm.total_fees" :precision="2" :step="10" :min="0" style="width: 100%" />
        </el-form-item>
        <el-divider>日期信息</el-divider>
        <el-form-item label="首次买入">
          <el-date-picker v-model="manualEntryForm.first_buy_date" value-format="YYYY-MM-DD" style="width: 100%" />
        </el-form-item>
        <el-form-item label="最后卖出">
          <el-date-picker v-model="manualEntryForm.last_sell_date" value-format="YYYY-MM-DD" style="width: 100%" />
        </el-form-item>
        <el-divider>盈亏计算</el-divider>
        <el-form-item label="盈亏预览">
          <div class="profit-preview">
            <div>最终盈亏: <strong :class="calculatedProfit >= 0 ? 'pnl-pos' : 'pnl-neg'">¥{{ calculatedProfit.toLocaleString() }}</strong></div>
            <div>盈亏比例: <strong :class="calculatedProfitPct >= 0 ? 'pnl-pos' : 'pnl-neg'">{{ calculatedProfitPct.toFixed(2) }}%</strong></div>
          </div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="manualEntryDialogVisible = false">取消</el-button>
        <el-button
          type="primary"
          @click="submitManualEntry"
          :disabled="!manualEntryForm.ts_code || !manualEntryForm.stock_name"
        >
          {{ isEditMode ? '确认更新' : '确认录入' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- 个股投研工作台 -->
    <StockWorkspaceDrawer
      v-model:visible="detailVisible"
      context="archived"
      :stock="detailStock"
      :stock-list="archivedStockList"
      @select-stock="(row) => { detailStock = row }"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, nextTick, onMounted, onActivated, onDeactivated, watch } from 'vue'
import { useStickyTableHorizontalScroll } from '../composables/useStickyTableHorizontalScroll'
import { getAccountRevision } from '../services/holdings'

defineOptions({ name: 'ArchivedHoldings' })
import { pinyin } from 'pinyin-pro'
import { Search } from '@element-plus/icons-vue'
import StockWorkspaceDrawer from '../components/StockWorkspaceDrawer.vue'
import EmptyState from '../components/EmptyState.vue'
import api from '../api'
import { useAccountStore } from '../stores/account'
import { storeToRefs } from 'pinia'
import { ElMessage, ElMessageBox } from 'element-plus'
import { isDelistedStock } from '../utils/stockStatus'

const store = useAccountStore()
const { currentAccountId } = storeToRefs(store)

const loading = ref(false)
const deleting = ref(false)
const recalculating = ref(false)
const archivedData = ref<any[]>([])
const archivedSearch = ref('')
const manageMode = ref(false)
const selectedIds = ref<number[]>([])

const fmtMoney = (val: any): string => {
  const n = Number(val ?? 0)
  return Number.isFinite(n) ? n.toLocaleString('zh-CN', { maximumFractionDigits: 2 }) : '0'
}

// 查看明细
const detailVisible = ref(false)
const detailStock = ref<any>(null)
const archivedStockList = computed(() =>
  sortedArchived.value
    .filter((r: any) => !isDelistedStock(r))
    .map((r: any) => ({ ...r, name: r.stock_name }))
)
const stockClickTitle = (row: any): string => {
  if (row?.delist_type === 'merger') return row.delist_note || '吸收合并退市'
  if (isDelistedStock(row)) return row?.delist_note || '该股票已退市'
  return '点击查看个股投研工作台'
}

const openDetail = (row: any) => {
  if (isDelistedStock(row)) {
    const label = row.delist_type === 'merger'
      ? (row.delist_note || '已吸收合并退市')
      : '已退市'
    ElMessage.warning(`${row.stock_name || row.ts_code}（${row.ts_code}）${label}`)
    return
  }
  detailStock.value = { ...row, name: row.stock_name }
  detailVisible.value = true
}

// 拼音首字母辅助
const toPinyinInitials = (text: string) => {
  try { return pinyin(text, { pattern: 'first', toneType: 'none' }).replace(/\s/g, '').toLowerCase() } catch { return '' }
}

const activeArchivedTab = ref('all')
const hasLoadedArchived = ref(false)
const archivedTabs = [
  { key: 'all',    label: '全部' },
  { key: 'profit', label: '盈利' },
  { key: 'loss',   label: '亏损' },
]

// 最近一条已清仓记录（优先按最后卖出日 last_sell_date，缺失时回退归档日期 archived_at；不受搜索/盈亏筛选影响）
const latestArchivedInfo = computed(() => {
  let best: {
    date: string
    dateSource: 'last_sell_date' | 'archived_at'
    stock_name: string
    ts_code: string
    archived_at: string
    id: number
  } | null = null
  for (const row of archivedData.value) {
    const sellDate = String(row?.last_sell_date || '').trim().slice(0, 10)
    const archTs = String(row?.archived_at || '').trim()
    const effDate = sellDate || archTs.slice(0, 10)
    if (!effDate) continue
    const id = Number(row?.id || 0)
    if (
      !best ||
      effDate > best.date ||
      (effDate === best.date && (archTs > best.archived_at || (archTs === best.archived_at && id > best.id)))
    ) {
      best = {
        date: effDate,
        dateSource: sellDate ? 'last_sell_date' : 'archived_at',
        stock_name: String(row?.stock_name || ''),
        ts_code: String(row?.ts_code || ''),
        archived_at: archTs,
        id,
      }
    }
  }
  return best
})

const latestArchivedTooltip = computed(() => {
  const info = latestArchivedInfo.value
  if (!info) return '当前账户暂无已清仓归档记录'
  const basis = info.dateSource === 'last_sell_date' ? '清仓日' : '归档日'
  const stock = [info.stock_name, info.ts_code].filter(Boolean).join(' ')
  const archNote = info.archived_at ? `｜归档于 ${info.archived_at}` : ''
  return `最近已清仓（${basis}）：${info.date}${stock ? ' ' + stock : ''}${archNote}`
})

const filteredArchived = computed(() => {
  const q = archivedSearch.value.trim().toLowerCase()
  let list = archivedData.value
  if (activeArchivedTab.value === 'profit') list = list.filter((h: any) => (h.total_profit ?? 0) > 0)
  else if (activeArchivedTab.value === 'loss') list = list.filter((h: any) => (h.total_profit ?? 0) <= 0)
  if (!q) return list
  return list.filter((h: any) => {
    const code = (h.ts_code || '').toLowerCase()
    const name = (h.stock_name || '').toLowerCase()
    const initials = toPinyinInitials(h.stock_name || '')
    return code.includes(q) || name.includes(q) || initials.includes(q)
  })
})

const sortState = ref<{ prop: string; order: 'ascending' | 'descending' } | null>(null)

const handleSortChange = ({ prop, order }: { prop: string; order: 'ascending' | 'descending' | null }) => {
  sortState.value = order && prop ? { prop, order } : null
}

const NUMERIC_SORT_PROPS = new Set([
  'total_buy_amount',
  'total_sell_amount',
  'total_dividend',
  'total_profit',
  'profit_pct',
  'total_fees',
])

const archivedTableRef = ref<any>(null)
const stickyScrollbarRef = ref<HTMLElement | null>(null)
const {
  hasHorizontalOverflow,
  spacerWidth,
  scrollLeft: tableScrollLeft,
  maxScrollLeft: tableMaxScrollLeft,
  onStickyScroll,
  scrollByDelta: scrollTableHorizontally,
  handleTableWheel,
  syncMetrics: syncTableScroll,
} = useStickyTableHorizontalScroll(archivedTableRef, stickyScrollbarRef)

const sortedArchived = computed(() => {
  const list = [...filteredArchived.value]
  if (!sortState.value) return list
  const { prop, order } = sortState.value
  const dir = order === 'ascending' ? 1 : -1
  const isNum = NUMERIC_SORT_PROPS.has(prop)
  list.sort((a: any, b: any) => {
    const va = a?.[prop]
    const vb = b?.[prop]
    const emptyA = va == null || va === '' || (isNum && !Number.isFinite(Number(va)))
    const emptyB = vb == null || vb === '' || (isNum && !Number.isFinite(Number(vb)))
    if (emptyA && emptyB) return 0
    if (emptyA) return 1
    if (emptyB) return -1
    if (isNum) return dir * (Number(va) - Number(vb))
    return dir * String(va).localeCompare(String(vb), 'zh-CN')
  })
  return list
})

const selectedIdSet = computed(() => new Set(selectedIds.value))

const isAllSelected = computed(() =>
  filteredArchived.value.length > 0 && filteredArchived.value.every((r: any) => selectedIdSet.value.has(r.id))
)

const enterManageMode = () => {
  if (loading.value || deleting.value || recalculating.value) return
  selectedIds.value = []
  manageMode.value = true
}

const exitManageMode = () => {
  manageMode.value = false
  selectedIds.value = []
}

const toggleSelect = (id: number) => {
  if (selectedIdSet.value.has(id)) {
    selectedIds.value = selectedIds.value.filter((item) => item !== id)
  } else {
    selectedIds.value = [...selectedIds.value, id]
  }
}

const toggleSelectAll = () => {
  if (isAllSelected.value) {
    selectedIds.value = []
  } else {
    selectedIds.value = filteredArchived.value.map((r: any) => r.id)
  }
}

const handleRowClick = (row: any) => {
  if (!manageMode.value || !row) return
  toggleSelect(row.id)
}

const getRowClass = ({ row }: { row: any }) => {
  if (!manageMode.value) return ''
  return selectedIdSet.value.has(row.id) ? 'is-manage-row is-row-selected' : 'is-manage-row'
}

const editSelected = () => {
  if (selectedIds.value.length !== 1) return
  const target = archivedData.value.find((r: any) => r.id === selectedIds.value[0])
  if (target) showEditDialog(target)
}

const confirmRecalculateSelected = async () => {
  if (loading.value || deleting.value || recalculating.value) return
  const accountId = currentAccountId.value
  if (selectedIds.value.length !== 1 || !accountId) return
  const target = archivedData.value.find((r: any) => r.id === selectedIds.value[0])
  if (!target) return

  try {
    await ElMessageBox.confirm(
      `确定按当前账户的完整交易流水重新核验并更新「${target.stock_name || target.ts_code}」（${target.ts_code}）的已清仓归档吗？原手工或旧版归档展示值将被核验后的重算结果替换。`,
      '按交易流水重算归档',
      {
        confirmButtonText: '确认重算',
        cancelButtonText: '取消',
        type: 'warning',
      }
    )
  } catch {
    return
  }
  if (accountId !== currentAccountId.value || recalculating.value) return

  recalculating.value = true
  try {
    const res = await api.post(`/api/archived/${encodeURIComponent(accountId)}`, {
      ts_code: target.ts_code,
      stock_name: target.stock_name || target.ts_code,
      archive_id: target.id,
    })
    if (accountId !== currentAccountId.value) return
    if (res.data?.status === 'success') {
      const p = Number(res.data.profit ?? 0)
      const pct = Number(res.data.profit_pct ?? 0)
      const sign = p > 0 ? '+' : ''
      ElMessage.success(`已按完整流水重算「${target.stock_name || target.ts_code}」归档（盈亏 ${sign}¥${fmtMoney(p)}，${pct.toFixed(2)}%）`)
      exitManageMode()
      fetchArchived()
    } else {
      ElMessage.error(res.data?.message || '重算归档失败')
    }
  } catch (error: any) {
    if (accountId !== currentAccountId.value) return
    ElMessage.error(error?.response?.data?.detail || '重算归档失败')
  } finally {
    if (accountId === currentAccountId.value) {
      recalculating.value = false
    }
  }
}

const confirmBatchDelete = async () => {
  if (loading.value || deleting.value || recalculating.value) return
  const accountId = currentAccountId.value
  const ids = [...selectedIds.value]
  if (ids.length === 0 || !accountId) return
  const msg = ids.length === 1
    ? (() => {
        const row = archivedData.value.find((r: any) => r.id === ids[0])
        return row ? `确定要删除「${row.stock_name}」（${row.ts_code}）的已清仓记录吗？` : '确定要删除选中的已清仓记录吗？'
      })()
    : `确定要删除选中的 ${ids.length} 条已清仓记录吗？`

  try {
    await ElMessageBox.confirm(msg, '删除已清仓记录', {
      confirmButtonText: '确定删除',
      cancelButtonText: '取消',
      type: 'warning',
      confirmButtonClass: 'el-button--danger',
    })
  } catch {
    return
  }
  if (accountId !== currentAccountId.value || deleting.value) return

  deleting.value = true
  let successCount = 0
  let failCount = 0
  const deletedIds = new Set<number>()
  try {
    for (const id of ids) {
      try {
        await api.delete(`/api/archived/${encodeURIComponent(accountId)}/${id}`)
        deletedIds.add(id)
        successCount++
      } catch {
        failCount++
      }
    }
    if (accountId === currentAccountId.value && deletedIds.size > 0) {
      archivedData.value = archivedData.value.filter((r: any) => !deletedIds.has(r.id))
    }
    if (failCount === 0) {
      ElMessage.success(`已删除 ${successCount} 条记录`)
    } else if (successCount > 0) {
      ElMessage.warning(`成功删除 ${successCount} 条，失败 ${failCount} 条`)
    } else {
      ElMessage.error('删除失败')
    }
    exitManageMode()
  } finally {
    deleting.value = false
  }
}

// 递增请求序号：快速切换账户时旧账户的迟到回包不能覆盖新数据
let archivedReqId = 0

const fetchArchived = async () => {
  const reqId = ++archivedReqId
  const accountId = currentAccountId.value
  if (!accountId) {
    archivedData.value = []
    hasLoadedArchived.value = false
    loading.value = false
    return
  }
  loading.value = true
  try {
    const res = await api.get(`/api/archived/${encodeURIComponent(accountId)}`)
    if (reqId !== archivedReqId || accountId !== currentAccountId.value) return
    if (res.data.status === 'success') {
      archivedData.value = res.data.data
      hasLoadedArchived.value = true
    }
  } catch (e) {
    if (reqId === archivedReqId) console.error(e)
  } finally {
    if (reqId === archivedReqId) loading.value = false
  }
}

const totalProfit = computed(() => {
  return archivedData.value.reduce((sum, row) => sum + (row.total_profit || 0), 0)
})

const totalDividend = computed(() => {
  return archivedData.value.reduce((sum, row) => sum + (row.total_dividend || 0), 0)
})

const winCount = computed(() =>
  archivedData.value.filter((row) => (row.total_profit ?? 0) > 0).length
)

const winRateText = computed(() => {
  if (archivedData.value.length === 0) return '—'
  return `${((winCount.value / archivedData.value.length) * 100).toFixed(1)}%`
})

// --- Manual Entry / Edit Dialog ---
const manualEntryDialogVisible = ref(false)
const manualEntryAccountId = ref('')
const isEditMode = ref(false)
const editingId = ref<number | null>(null)

const manualEntryForm = ref({
  ts_code: '',
  stock_name: '',
  total_buy_amount: 0,
  total_sell_amount: 0,
  total_dividend: 0,
  total_fees: 0,
  first_buy_date: '',
  last_sell_date: ''
})

const calculatedProfit = computed(() => {
  // 与后端归档口径一致：最终盈亏必须扣除交易费用
  return manualEntryForm.value.total_sell_amount + manualEntryForm.value.total_dividend
    - manualEntryForm.value.total_buy_amount - (manualEntryForm.value.total_fees || 0)
})

const calculatedProfitPct = computed(() => {
  if (manualEntryForm.value.total_buy_amount <= 0) return 0
  return (calculatedProfit.value / manualEntryForm.value.total_buy_amount) * 100
})

// Stock name lookup for manual entry
const lookingUpStock = ref(false)

const lookupArchivedStockName = async () => {
  if (!manualEntryForm.value.ts_code) return

  lookingUpStock.value = true
  try {
    let code = manualEntryForm.value.ts_code.toUpperCase().trim()
    if (!code.includes('.')) {
      // Auto-append exchange suffix (可转债：110/113→SH，123/127/128→SZ，与 import_flow.py 保持一致)
      if (code.startsWith('6') || code.startsWith('110') || code.startsWith('113')) {
        code = code + '.SH'
      } else if (code.startsWith('0') || code.startsWith('3') || code.startsWith('123') || code.startsWith('127') || code.startsWith('128')) {
        code = code + '.SZ'
      }
    }
    manualEntryForm.value.ts_code = code

    const response = await api.get(`/api/stocks/info/${code}`)
    if (response.data.status === 'success' && response.data.data) {
      manualEntryForm.value.stock_name = response.data.data.name || ''
    } else {
      ElMessage.warning('未找到该股票，请检查代码是否正确')
    }
  } catch (error) {
    console.error('Stock lookup error:', error)
    ElMessage.error('查询失败，请手动输入股票名称')
  } finally {
    lookingUpStock.value = false
  }
}

const showManualEntryDialog = () => {
  manualEntryAccountId.value = currentAccountId.value
  isEditMode.value = false
  editingId.value = null
  manualEntryForm.value = {
    ts_code: '',
    stock_name: '',
    total_buy_amount: 0,
    total_sell_amount: 0,
    total_dividend: 0,
    total_fees: 0,
    first_buy_date: '',
    last_sell_date: ''
  }
  manualEntryDialogVisible.value = true
}

const showEditDialog = (row: any) => {
  manualEntryAccountId.value = currentAccountId.value
  isEditMode.value = true
  editingId.value = row.id
  manualEntryForm.value = {
    ts_code: row.ts_code,
    stock_name: row.stock_name,
    total_buy_amount: row.total_buy_amount,
    total_sell_amount: row.total_sell_amount,
    total_dividend: row.total_dividend,
    total_fees: row.total_fees,
    first_buy_date: row.first_buy_date,
    last_sell_date: row.last_sell_date
  }
  manualEntryDialogVisible.value = true
}

const submitManualEntry = async () => {
  if (!currentAccountId.value || manualEntryAccountId.value !== currentAccountId.value) return
  const accountId = currentAccountId.value

  try {
    const payload = {
      ts_code: manualEntryForm.value.ts_code.toUpperCase(),
      stock_name: manualEntryForm.value.stock_name,
      total_buy_amount: manualEntryForm.value.total_buy_amount,
      total_sell_amount: manualEntryForm.value.total_sell_amount,
      total_dividend: manualEntryForm.value.total_dividend,
      total_fees: manualEntryForm.value.total_fees,
      total_profit: calculatedProfit.value,
      profit_pct: calculatedProfitPct.value,
      first_buy_date: manualEntryForm.value.first_buy_date,
      last_sell_date: manualEntryForm.value.last_sell_date
    }

    if (isEditMode.value && editingId.value) {
      const response = await api.put(
        `/api/archived/${encodeURIComponent(accountId)}/${editingId.value}`,
        payload
      )
      if (accountId !== currentAccountId.value) return
      if (response.data.status === 'success') {
        ElMessage.success('已清仓记录更新成功！')
        manualEntryDialogVisible.value = false
        exitManageMode()
        fetchArchived()
      } else {
        ElMessage.error(response.data.message || '更新失败')
      }
    } else {
      const response = await api.post(
        `/api/archived/${encodeURIComponent(accountId)}/manual`,
        payload
      )
      if (accountId !== currentAccountId.value) return
      if (response.data.status === 'success') {
        ElMessage.success('已清仓股票录入成功！')
        manualEntryDialogVisible.value = false
        fetchArchived()
      } else {
        ElMessage.error(response.data.message || '录入失败')
      }
    }
  } catch (error: any) {
    ElMessage.error(error.response?.data?.detail || '请求失败')
  }
}

watch([activeArchivedTab, archivedSearch], () => {
  selectedIds.value = []
})

const isRouteActive = ref(true)
let accountDirty = false
let lastLoadedRev = -1

watch(currentAccountId, () => {
  exitManageMode()
  recalculating.value = false
  archivedData.value = []
  hasLoadedArchived.value = false
  manualEntryDialogVisible.value = false
  manualEntryAccountId.value = ''
  editingId.value = null
  detailVisible.value = false
  detailStock.value = null
  if (!isRouteActive.value) {
    accountDirty = true
    return
  }
  accountDirty = false
  lastLoadedRev = getAccountRevision(currentAccountId.value)
  fetchArchived()
}, { flush: 'sync' })

onActivated(() => {
  isRouteActive.value = true
  const curRev = getAccountRevision(currentAccountId.value)
  if (accountDirty || curRev !== lastLoadedRev) {
    accountDirty = false
    lastLoadedRev = curRev
    fetchArchived()
  }
  nextTick(() => syncTableScroll())
})

onDeactivated(() => {
  isRouteActive.value = false
})

watch([() => sortedArchived.value.length, manageMode], () => {
  nextTick(() => syncTableScroll())
})

onMounted(() => {
  fetchArchived()
})
</script>

<style scoped>
.archived-holdings {
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.loading-area {
  padding: 20px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
}

/* ── Top 3 Summary Cards (aligned with CapitalFlows) ── */
.summary-cards {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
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

.card-value-row {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}

.card-value {
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.02em;
  font-family: 'SF Mono', 'Menlo', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  color: var(--text-color);
}

.card-value.pnl-pos {
  color: var(--danger-color);
}

.card-value.pnl-neg {
  color: var(--success-color);
}

.card-unit {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-secondary);
}

.card-sub {
  font-size: 12px;
  color: var(--text-muted);
  font-variant-numeric: tabular-nums;
}

/* ── Unified Single-Row Toolbar ── */
.archived-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px 16px;
}

.toolbar-left {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}

.archived-toolbar .seg-tabs {
  margin-bottom: 0;
}

.search-input {
  width: 220px;
}

.search-count {
  font-size: 12px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}

.toolbar-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.pill-btn {
  border-radius: 980px;
}

/* ── Table cells ── */
.archived-table-card {
  overflow: visible;
}

.archived-table-card :deep(.el-table__header th.el-table__cell),
.archived-table-card :deep(.el-table__header th.el-table__cell .cell) {
  text-align: center !important;
  justify-content: center;
}

.cell-stock {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  text-align: left;
  gap: 2px;
  line-height: 1.3;
}

.stock-name-line {
  display: inline-flex;
  align-items: center;
  justify-content: flex-start;
  gap: 6px;
  flex-wrap: wrap;
}

.is-delisted-name {
  color: var(--text-secondary);
}

.delisted-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10.5px;
  font-weight: 600;
  line-height: 1.4;
  white-space: nowrap;
  color: #f59e0b;
  background: rgba(245, 158, 11, 0.14);
  border: 1px solid rgba(245, 158, 11, 0.30);
}

.delisted-badge--merger {
  color: #38bdf8;
  background: rgba(56, 189, 248, 0.13);
  border-color: rgba(56, 189, 248, 0.30);
}

[data-theme="light"] .delisted-badge {
  color: #b45309;
  background: rgba(245, 158, 11, 0.12);
  border-color: rgba(217, 119, 6, 0.28);
}

[data-theme="light"] .delisted-badge--merger {
  color: #0369a1;
  background: rgba(14, 165, 233, 0.10);
  border-color: rgba(2, 132, 199, 0.26);
}

.stock-link-btn {
  border: 0;
  background: transparent;
  padding: 0;
  color: var(--text-color);
  font-family: inherit;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  text-align: left;
  width: fit-content;
  transition: color 0.12s ease;
}

.stock-link-btn:hover {
  color: var(--primary-color);
  text-decoration: underline;
}

.stock-link-code {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 11px;
  font-weight: 400;
  color: var(--text-muted);
}

.mono-num {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}

.mono-date {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--text-secondary);
}

.pnl-bold {
  font-weight: 600;
}

.text-muted {
  color: var(--text-muted);
}

/* ── Manage mode checkbox & row state ── */
.row-checkbox {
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
  cursor: pointer;
  transition: all 0.14s ease;
}

.row-checkbox.checked {
  background: var(--primary-color);
  border-color: var(--primary-color);
}

:deep(.is-manage-row) {
  cursor: pointer;
}

:deep(.is-row-selected td) {
  background: var(--primary-glow) !important;
}

.profit-preview {
  padding: 12px;
  background: var(--card-bg);
  border-radius: 6px;
  line-height: 1.8;
}

@media (max-width: 700px) {
  .summary-cards {
    grid-template-columns: minmax(0, 1fr);
  }
  .search-input {
    width: 100%;
  }
}
</style>
