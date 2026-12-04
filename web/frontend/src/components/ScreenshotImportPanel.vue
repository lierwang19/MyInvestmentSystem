<template>
  <div class="ss-panel">
    <!-- ── Paste / File Zone ── -->
    <div v-if="!parseResult" class="upload-section paste-section">
      <div
        class="paste-zone"
        :class="{ 'paste-zone--focused': pasteFocused, 'paste-zone--ready': !!selectedFile }"
        tabindex="0"
        @paste="handlePaste"
        @focus="pasteFocused = true"
        @blur="pasteFocused = false"
        @click="focusPasteZone"
        ref="pasteZoneRef"
      >
        <template v-if="!selectedFile">
          <el-icon class="paste-icon" size="40"><ScaleToOriginal /></el-icon>
          <p class="paste-title">点击此处激活，然后 <kbd>Ctrl+V</kbd> 粘贴截图</p>
          <p class="paste-hint">支持券商 App 对账单截图（买卖、分红、红利税、送股、配股及银行转证券/证券转银行）</p>
        </template>
        <template v-else>
          <el-icon class="paste-icon paste-icon--ok" size="40"><CircleCheck /></el-icon>
          <p class="paste-title paste-title--ok">截图已就绪，点击「开始识别」</p>
          <p class="paste-hint">若需重新粘贴或更换图片，再次 Ctrl+V 或重新选择文件</p>
        </template>
      </div>

      <div class="parse-options">
        <el-form inline label-width="70px">
          <el-form-item label="目标账户">
            <el-select v-model="selectedAccountId" placeholder="选择账户（可选）" clearable style="width:160px">
              <el-option
                v-for="acc in accounts"
                :key="acc.id"
                :label="acc.name"
                :value="acc.id"
              />
            </el-select>
          </el-form-item>
          <el-form-item label="截图年份">
            <el-input-number
              v-model="selectedYear"
              :min="2000"
              :max="2099"
              :controls="false"
              style="width: 90px"
              @change="onYearUserChange"
            />
          </el-form-item>
          <el-form-item>
            <input
              ref="fileInputRef"
              type="file"
              accept="image/png,image/jpeg,image/bmp,image/webp"
              class="hidden-file-input"
              @change="handleFileInput"
            />
            <el-button size="small" @click="triggerFilePick">选择图片文件</el-button>
          </el-form-item>
        </el-form>
      </div>

      <div class="parse-btn-row">
        <el-button v-if="showCancel" @click="emit('cancel')">取消</el-button>
        <el-button
          type="primary"
          size="large"
          :disabled="!selectedFile"
          :loading="parsing"
          @click="doParse"
        >
          <el-icon><Search /></el-icon>
          开始识别
        </el-button>
      </div>
    </div>

    <!-- ── Parse Summary Bar & Account Mismatch Warning ── -->
    <template v-if="parseResult">
      <div v-if="accountMismatch && detectedAccount" class="mismatch-banner">
        <el-alert type="warning" show-icon :closable="false">
          <template #title>
            检测到截图可能属于账户「{{ detectedAccount.name }}」，当前选中目标为「{{ currentTargetAccountName }}」，请核对避免导错账户！
          </template>
          <div class="mismatch-actions">
            <el-button type="warning" size="small" :loading="parsing" @click="switchToDetectedAccount">
              切换为「{{ detectedAccount.name }}」并重新识别
            </el-button>
          </div>
        </el-alert>
      </div>

      <div class="summary-bar">
        <el-tag type="primary" effect="plain">目标账户：{{ currentTargetAccountName }}</el-tag>
        <el-tag type="info">共 {{ liveSummary.total }} 条</el-tag>
        <el-tag type="success">✓ 匹配 {{ liveSummary.matched }}</el-tag>
        <el-tag v-if="appliedYear" type="info" effect="plain">年份 {{ appliedYear }}</el-tag>
        <el-tag v-if="liveSummary.unmatched > 0" type="warning">
          ⚠ 未匹配 {{ liveSummary.unmatched }}
        </el-tag>
        <el-tag v-if="liveSummary.ambiguous > 0" type="warning">
          ⚠ 重名 {{ liveSummary.ambiguous }}
        </el-tag>
        <el-tag v-if="liveSummary.pendingBasis > 0" type="warning">
          📝 待补基数 {{ liveSummary.pendingBasis }}
        </el-tag>
        <el-tag v-if="liveSummary.duplicates > 0" type="danger">
          ✗ 疑似重复 {{ liveSummary.duplicates }}
        </el-tag>
        <div class="summary-spacer" />
        <el-button text size="small" @click="resetUpload">重新粘贴 / 换图</el-button>
      </div>

      <!-- ── Preview Table ── -->
      <el-table
        :data="rows"
        :max-height="inline ? 520 : 460"
        class="preview-table"
        :row-class-name="rowClassName"
      >
        <!-- 勾选列 -->
        <el-table-column width="50" align="center">
          <template #default="{ row }">
            <el-checkbox
              v-model="row._checked"
              :disabled="row.duplicate_status === 'duplicate'"
            />
          </template>
        </el-table-column>

        <!-- 类型 -->
        <el-table-column label="类型" width="90" align="center">
          <template #default="{ row }">
            <el-tag :type="typeTagType(row.trans_type)" size="small">
              {{ typeLabel(row.trans_type) }}
            </el-tag>
          </template>
        </el-table-column>

        <!-- 股票 / 摘要 -->
        <el-table-column label="股票 / 流水" min-width="200">
          <template #default="{ row }">
            <span v-if="isCapitalFlowType(row.trans_type)" class="stock-matched">
              <span class="stock-name">银证转账</span>
              <span class="stock-code">{{ row.matched_name || row.stock_name }}</span>
            </span>
            <!-- matched -->
            <span v-else-if="row.match_status === 'matched'" class="stock-matched">
              <span class="stock-code">{{ row.ts_code }}</span>
              <span class="stock-name">{{ row.matched_name }}</span>
            </span>
            <!-- unmatched: inline search -->
            <div v-else-if="row.match_status === 'unmatched'" class="stock-unmatched">
              <div class="unmatched-hint">
                <span class="unmatched-label">⚠ "{{ row.stock_name }}" 未自动匹配</span>
                <span class="unmatched-tip">请在下方搜索正确股票</span>
              </div>
              <StockSearch
                mode="market"
                :placeholder="'搜索 ' + row.stock_name"
                @update:modelValue="(s: any) => applyStockSelect(row, s)"
              />
            </div>
            <!-- ambiguous: select from candidates -->
            <div v-else-if="row.match_status === 'ambiguous'" class="stock-ambiguous">
              <el-select
                v-model="row.ts_code"
                placeholder="重名，请选择"
                size="small"
                style="width:190px"
                @change="(v: string) => applyAmbiguousSelect(row, v)"
              >
                <el-option
                  v-for="c in row.candidates"
                  :key="c.ts_code"
                  :value="c.ts_code"
                  :label="`${c.ts_code} ${c.name}`"
                >
                  <span>{{ c.ts_code }}</span>
                  <span class="cand-name">{{ c.name }}</span>
                  <span class="cand-ind">{{ c.industry }}</span>
                </el-option>
              </el-select>
            </div>
            <!-- cache unavailable -->
            <el-tag v-else type="danger" size="small">股票缓存不可用</el-tag>
          </template>
        </el-table-column>

        <!-- 价格 / 金额 -->
        <el-table-column label="价格 / 金额" width="120">
          <template #default="{ row }">
            <el-input-number
              v-model="row.api_price"
              :min="0"
              :precision="isCapitalFlowType(row.trans_type) || row.trans_type === 'DIVIDEND_TAX' ? 2 : 3"
              :controls="false"
              :disabled="!!row._origDuplicate"
              size="small"
              style="width:108px"
              :class="{
                'field-invalid': row._checked && (
                  isCapitalFlowType(row.trans_type) ? !(row.api_price > 0) : row.api_price < 0
                )
              }"
            />
          </template>
        </el-table-column>

        <!-- 数量 / 持股基数 -->
        <el-table-column label="数量 / 基数" width="130">
          <template #default="{ row }">
            <span v-if="isCapitalFlowType(row.trans_type)" class="text-muted">—</span>
            <div v-else-if="row.trans_type === 'DIVIDEND_TAX'" class="tax-basis-cell">
              <span class="basis-label">基数</span>
              <el-input-number
                v-model="row._shareBasis"
                :min="0"
                :precision="0"
                :controls="false"
                :disabled="row.duplicate_status === 'duplicate' && !row._canPromoteBasis"
                size="small"
                :placeholder="row._canPromoteBasis ? '可补填' : '未知'"
                style="width:76px"
                @update:model-value="() => syncDuplicateBasisPromotion(row)"
              />
            </div>
            <div v-else class="qty-cell">
              <el-input-number
                v-model="row._displayQty"
                :min="0"
                :precision="0"
                :controls="false"
                :disabled="!!row._origDuplicate"
                size="small"
                style="width:100px"
                :class="{ 'field-invalid': row._checked && !(row._displayQty > 0) }"
              />
              <div
                v-if="row.trans_type === 'DIVIDEND' && Math.abs(Math.round(Number(row._displayQty) || 0)) === 1"
                class="tax-basis-cell"
              >
                <span class="basis-label">基数</span>
                <el-input-number
                  v-model="row._shareBasis"
                  :min="0"
                  :precision="0"
                  :controls="false"
                  :disabled="row.duplicate_status === 'duplicate' && !row._canPromoteBasis"
                  size="small"
                  :placeholder="row._canPromoteBasis ? '可补填' : '未知'"
                  style="width:76px"
                  @update:model-value="() => syncDuplicateBasisPromotion(row)"
                />
              </div>
            </div>
          </template>
        </el-table-column>

        <!-- 日期 -->
        <el-table-column label="日期" width="140">
          <template #default="{ row }">
            <el-date-picker
              v-model="row.date"
              type="date"
              format="YYYY-MM-DD"
              value-format="YYYY-MM-DD"
              :disabled="!!row._origDuplicate"
              size="small"
              style="width:130px"
              :class="{ 'field-invalid': row._checked && !row.date }"
            />
          </template>
        </el-table-column>

        <!-- 重复状态 / 导入结果 -->
        <el-table-column label="重复检查" width="140" align="center">
          <template #default="{ row }">
            <div v-if="row._errorMsg" class="row-error-wrap">
              <el-tag type="danger" size="small">❌ 失败</el-tag>
              <div class="row-error-msg">{{ row._errorMsg }}</div>
            </div>
            <el-tag v-else-if="row.duplicate_status === 'duplicate'" type="danger" size="small">
              ❌ 已存在
            </el-tag>
            <el-tag v-else-if="row.duplicate_status === 'maybe_duplicate'" type="warning" size="small">
              ⚠ 疑似重复
            </el-tag>
            <el-tag v-else-if="row.duplicate_status === 'pending_basis'" type="warning" size="small">
              📝 待补基数
            </el-tag>
            <el-tag v-else-if="row.duplicate_status === 'new'" type="success" size="small">
              ✓ 新
            </el-tag>
            <el-tooltip v-else content="未选择账户，跳过重复检查" placement="top">
              <span class="text-muted">未检查</span>
            </el-tooltip>
          </template>
        </el-table-column>

        <!-- 操作 -->
        <el-table-column label="操作" width="70" align="center">
          <template #default="{ $index }">
            <el-button text type="danger" size="small" @click="removeRow($index)">删除</el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="panel-footer">
        <span class="panel-fee-tip">买入/卖出经截图导入时按暂估税费记账（标「估」），后续导入券商流水将自动核销替换</span>
        <div class="panel-footer-actions">
          <el-button v-if="showCancel" @click="emit('cancel')">取消</el-button>
          <el-button
            type="primary"
            :loading="importing"
            :disabled="checkedValid.length === 0"
            @click="doImport"
          >
            确认导入 {{ checkedValid.length > 0 ? `(${checkedValid.length} 条)` : '' }}
          </el-button>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, nextTick } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Search, ScaleToOriginal, CircleCheck } from '@element-plus/icons-vue'
import { storeToRefs } from 'pinia'
import { useAccountStore } from '../stores/account'
import {
  screenshotImportService,
  type ParsedTransaction,
  type ImportTransactionItem,
} from '../services/screenshotImport'
import StockSearch from './StockSearch.vue'

const props = withDefaults(defineProps<{
  inline?: boolean
  showCancel?: boolean
  active?: boolean
  syncStoreOnAccountSwitch?: boolean
}>(), {
  inline: false,
  showCancel: true,
  active: true,
  syncStoreOnAccountSwitch: false,
})

const emit = defineEmits<{
  (e: 'cancel'): void
  (e: 'completed'): void
  (e: 'success', payload: { accountId: string }): void
}>()

const store = useAccountStore()
const { accounts, currentAccountId } = storeToRefs(store)

const selectedFile = ref<File | null>(null)
const selectedYear = ref(new Date().getFullYear())
const yearExplicit = ref(false)
const selectedAccountId = ref<string>(currentAccountId.value || '')
const parsing = ref(false)
const importing = ref(false)
const pasteFocused = ref(false)
const pasteZoneRef = ref<HTMLElement | null>(null)
const fileInputRef = ref<HTMLInputElement | null>(null)

interface RowData extends ParsedTransaction {
  _checked: boolean
  _displayQty: number
  _shareBasis?: number
  _errorMsg?: string
  _origDuplicate?: boolean
  _canPromoteBasis?: boolean
}

const parseResult = ref(false)
const parsedAccountId = ref<string>('')
let parseReqId = 0
const rows = ref<RowData[]>([])
const previewDuplicates = ref<ImportTransactionItem[]>([])
const previewId = ref<string | undefined>(undefined)
const detectedYear = ref<number | null>(null)
const appliedYear = ref<number | undefined>(undefined)
const detectedAccount = ref<{ id: string; name: string } | null>(null)
const accountMismatch = ref(false)

const currentTargetAccountName = computed(() => {
  const found = accounts.value.find((a: any) => a.id === selectedAccountId.value)
  return found?.name || selectedAccountId.value || '未选择'
})

const liveSummary = computed(() => ({
  total: rows.value.length,
  matched: rows.value.filter(r => r.match_status === 'matched').length,
  unmatched: rows.value.filter(r => r.match_status === 'unmatched').length,
  ambiguous: rows.value.filter(r => r.match_status === 'ambiguous').length,
  duplicates: rows.value.filter(r =>
    r.duplicate_status === 'duplicate' || r.duplicate_status === 'maybe_duplicate'
  ).length,
  pendingBasis: rows.value.filter(r => r.duplicate_status === 'pending_basis').length,
}))

watch(() => props.active, (v) => {
  if (v) {
    if (currentAccountId.value && !parseResult.value) {
      selectedAccountId.value = currentAccountId.value
    }
    nextTick(() => pasteZoneRef.value?.focus())
  }
}, { immediate: true })

watch(currentAccountId, (id) => {
  if (!props.inline) return
  const nextId = id || ''
  if (nextId === selectedAccountId.value) return
  const hadParse = parseResult.value
  parseReqId++
  parsing.value = false
  selectedAccountId.value = nextId
  parsedAccountId.value = ''
  previewId.value = undefined
  previewDuplicates.value = []
  rows.value = []
  detectedAccount.value = null
  accountMismatch.value = false
  if (hadParse && selectedFile.value && nextId) {
    void doParse()
  } else {
    parseResult.value = false
  }
})

function isCapitalFlowType(t: string): boolean {
  return t === 'DEPOSIT' || t === 'WITHDRAW' || t === 'FEE'
}

function focusPasteZone() {
  pasteZoneRef.value?.focus()
}

function triggerFilePick() {
  fileInputRef.value?.click()
}

function handleFileInput(e: Event) {
  const input = e.target as HTMLInputElement
  const f = input.files?.[0]
  if (f) {
    selectedFile.value = f
    ElMessage.success(`已选择图片：${f.name}`)
  }
  input.value = ''
}

function onYearUserChange() {
  yearExplicit.value = true
}

function handlePaste(event: ClipboardEvent) {
  const items = event.clipboardData?.items
  if (!items) return
  for (const item of items) {
    if (item.type.startsWith('image/')) {
      const blob = item.getAsFile()
      if (blob) {
        selectedFile.value = blob
        ElMessage.success('已粘贴截图，点击「开始识别」')
        break
      }
    }
  }
}

async function doParse() {
  if (!selectedFile.value) return
  const reqId = ++parseReqId
  const reqAccountId = selectedAccountId.value
  parsing.value = true
  try {
    const res = await screenshotImportService.parse(
      selectedFile.value,
      selectedYear.value,
      reqAccountId || undefined,
      yearExplicit.value ? true : undefined,
    )
    if (reqId !== parseReqId || selectedAccountId.value !== reqAccountId) return
    if (res.data.status === 'success') {
      parseResult.value = true
      parsedAccountId.value = reqAccountId
      previewId.value = res.data.preview_id
      previewDuplicates.value = res.data.preview_duplicates || []
      detectedYear.value = res.data.detected_year ?? null
      appliedYear.value = res.data.applied_year ?? selectedYear.value
      if (!yearExplicit.value && res.data.applied_year) {
        selectedYear.value = res.data.applied_year
      }
      detectedAccount.value = res.data.detected_account ?? null
      accountMismatch.value = Boolean(res.data.account_mismatch)
      rows.value = res.data.data.map((rec) => {
        const isOrigDup = rec.duplicate_status === 'duplicate'
        const isEquity = rec.trans_type === 'DIVIDEND' || rec.trans_type === 'DIVIDEND_TAX'
        const canPromoteBasis =
          isOrigDup &&
          isEquity &&
          (rec.matched_db_basis_unknown === true ||
            (rec.matched_db_basis_unknown == null && !(rec.ocr_quantity > 0)))
        return {
          ...rec,
          _checked: (rec.duplicate_status === 'new' || rec.duplicate_status === 'pending_basis') && rec.match_status !== 'cache_unavailable',
          _displayQty: (rec.trans_type === 'DIVIDEND_TAX' || isCapitalFlowType(rec.trans_type)) ? 1 : Math.abs(rec.api_amount),
          _shareBasis:
            (rec.trans_type === 'DIVIDEND_TAX' ||
              (rec.trans_type === 'DIVIDEND' && Math.abs(Math.round(rec.api_amount)) === 1)) &&
            rec.ocr_quantity > 0
              ? rec.ocr_quantity
              : undefined,
          _errorMsg: undefined,
          _origDuplicate: isOrigDup,
          _canPromoteBasis: canPromoteBasis,
        }
      })
    }
  } catch (e: any) {
    if (reqId === parseReqId) {
      ElMessage.error(e?.response?.data?.detail || '识别失败，请检查图片格式')
    }
  } finally {
    if (reqId === parseReqId) {
      parsing.value = false
    }
  }
}

async function switchToDetectedAccount() {
  if (!detectedAccount.value) return
  selectedAccountId.value = detectedAccount.value.id
  if (props.syncStoreOnAccountSwitch) {
    store.switchAccount(detectedAccount.value.id)
  }
  await doParse()
}

function typeLabel(t: string): string {
  const map: Record<string, string> = {
    BUY: '买入', SELL: '卖出', DIVIDEND: '分红',
    SPLIT: '送股', RIGHTS: '配股', DIVIDEND_TAX: '红利税',
    DEPOSIT: '入金', WITHDRAW: '出金', FEE: '费用',
  }
  return map[t] || t
}

function typeTagType(t: string): string {
  if (t === 'BUY' || t === 'DEPOSIT') return 'success'
  if (t === 'SELL') return 'danger'
  if (t === 'WITHDRAW' || t === 'FEE') return 'warning'
  if (t === 'DIVIDEND') return 'primary'
  if (t === 'DIVIDEND_TAX') return 'info'
  return ''
}

function rowClassName({ row }: { row: RowData }) {
  if (row.duplicate_status === 'duplicate') return 'row-duplicate'
  if (row.match_status !== 'matched') return 'row-warn'
  return ''
}

function applyStockSelect(row: RowData, stock: any) {
  row.ts_code = stock.ts_code
  row.matched_name = stock.name
  row.match_status = 'matched'
}

function applyAmbiguousSelect(row: RowData, tsCode: string) {
  const cand = row.candidates?.find((c) => c.ts_code === tsCode)
  if (cand) {
    row.matched_name = cand.name
    row.match_status = 'matched'
  }
}

function syncDuplicateBasisPromotion(row: RowData) {
  if (!row._canPromoteBasis) return
  const validBasis =
    row._shareBasis != null &&
    Number.isFinite(Number(row._shareBasis)) &&
    Math.round(Number(row._shareBasis)) > 0
  if (validBasis) {
    if (row.duplicate_status === 'duplicate') {
      row.duplicate_status = 'pending_basis'
      row._checked = true
    }
  } else if (row._origDuplicate && row.duplicate_status === 'pending_basis') {
    row.duplicate_status = 'duplicate'
    row._checked = false
  }
}

watch(
  rows,
  (list) => {
    for (const r of list) {
      syncDuplicateBasisPromotion(r)
    }
  },
  { deep: true },
)

function removeRow(index: number) {
  rows.value.splice(index, 1)
}

function buildSubmitAmount(transType: string, displayQty: number): number {
  if (transType === 'SELL') return -Math.abs(displayQty)
  if (transType === 'DIVIDEND_TAX' || isCapitalFlowType(transType)) return 1
  return Math.abs(displayQty)
}

function isRowValid(row: RowData): boolean {
  if (!row._checked) return false
  if (row.duplicate_status === 'duplicate') return false
  if (row.match_status !== 'matched') return false
  if (isCapitalFlowType(row.trans_type)) {
    if (!(row.api_price > 0)) return false
  } else {
    if (row.api_price < 0) return false
    if (row.trans_type !== 'DIVIDEND_TAX' && !(row._displayQty > 0)) return false
  }
  if (!row.date) return false
  return true
}

const checkedValid = computed(() => rows.value.filter(isRowValid))

function buildShareBasis(row: RowData): number | undefined {
  const confirmedBasis =
    row._shareBasis != null && Number.isFinite(Number(row._shareBasis)) && Math.round(Number(row._shareBasis)) > 0
      ? Math.round(Number(row._shareBasis))
      : undefined
  if (row.trans_type === 'DIVIDEND_TAX') {
    return confirmedBasis
  }
  if (row.trans_type === 'DIVIDEND') {
    const editedQty = Math.abs(Math.round(Number(row._displayQty) || 0))
    if (editedQty === 1) {
      return confirmedBasis
    }
    return editedQty > 0 ? editedQty : undefined
  }
  return undefined
}

function formatMaybeDupLine(r: RowData): string {
  const lbl = typeLabel(r.trans_type)
  if (isCapitalFlowType(r.trans_type)) {
    return `• ${lbl}  ${r.date}  ¥${Number(r.api_price || 0).toFixed(2)}  (${r.matched_name || r.stock_name})`
  }
  return `• ${r.matched_name || r.stock_name}  ${r.date}  ${lbl}  ¥${r.api_price}  ${Math.abs(r._displayQty)} 股`
}

async function doImport() {
  if (importing.value) return
  if (!selectedAccountId.value) {
    ElMessage.warning('请先选择账户')
    return
  }
  if (parsedAccountId.value && parsedAccountId.value !== selectedAccountId.value) {
    ElMessage.warning('目标账户已切换，请先重新识别预览')
    return
  }
  if (checkedValid.value.length === 0) {
    ElMessage.warning('没有可导入的有效条目')
    return
  }

  // 弹窗确认前即冻结目标账户、解析代次、预览会话 ID 与完整载荷快照，防止确认挂起期间切户重解析造成跨账户错导
  const targetAccountId = selectedAccountId.value
  const submitParseId = parseReqId
  const submitPreviewId = previewId.value
  const submittedRows = [...checkedValid.value]
  const transactions: ImportTransactionItem[] = submittedRows.map((row) => ({
    row_index: row.row_index,
    ts_code: isCapitalFlowType(row.trans_type) ? '' : (row.ts_code || ''),
    name: row.matched_name || row.stock_name,
    trans_type: row.trans_type,
    price: row.api_price,
    amount: buildSubmitAmount(row.trans_type, row._displayQty),
    date: row.date,
    time: row.time || '',
    batch_occurrence_index: row.batch_occurrence_index,
    batch_sig_hash: row.batch_sig_hash,
    share_basis: buildShareBasis(row),
    matched_db_id:
      row.duplicate_status === 'pending_basis' ||
      (isCapitalFlowType(row.trans_type) && row.duplicate_status === 'maybe_duplicate')
        ? (row.matched_db_id ?? undefined)
        : undefined,
    allow_duplicate: isCapitalFlowType(row.trans_type) && row.duplicate_status === 'maybe_duplicate' ? true : undefined,
  }))

  const submittedRowIndexes = new Set(
    submittedRows.map(r => r.row_index).filter((v): v is number => v != null)
  )
  const submittedPendingIds = new Set(
    submittedRows
      .filter(r => r.duplicate_status === 'pending_basis' && r.matched_db_id != null)
      .map(r => r.matched_db_id!)
  )
  const effectiveExcludedDuplicates = previewDuplicates.value.filter(ex => {
    if (ex.row_index != null && submittedRowIndexes.has(ex.row_index)) return false
    if (ex.matched_db_id != null && submittedPendingIds.has(ex.matched_db_id)) return false
    return true
  })

  const maybeRows = submittedRows.filter(r => r.duplicate_status === 'maybe_duplicate')
  importing.value = true
  try {
    if (maybeRows.length > 0) {
      const lines = maybeRows.map(formatMaybeDupLine).join('\n')
      try {
        await ElMessageBox.confirm(
          `以下 ${maybeRows.length} 条记录在同日存在相同价格/金额的记录，疑似重复：\n\n${lines}\n\n确认仍要导入？`,
          '疑似重复，请确认',
          {
            type: 'warning',
            confirmButtonText: '仍要导入',
            cancelButtonText: '取消',
            customClass: 'dup-confirm-box',
          }
        )
      } catch {
        return
      }
      if (
        submitParseId !== parseReqId ||
        selectedAccountId.value !== targetAccountId ||
        (parsedAccountId.value && parsedAccountId.value !== targetAccountId) ||
        previewId.value !== submitPreviewId
      ) {
        ElMessage.warning('目标账户或预览结果已变更，已取消导入，请重新核对预览')
        return
      }
    }

    try {
      const res = await screenshotImportService.importTrades(
        targetAccountId,
        transactions,
        effectiveExcludedDuplicates,
        submitPreviewId,
      )
      if (res.data.status === 'success' || res.data.status === 'partial') {
        const staleView =
          submitParseId !== parseReqId ||
          selectedAccountId.value !== targetAccountId ||
          previewId.value !== submitPreviewId
        const { created, duplicate_skipped, errors, basis_backfilled = 0 } = res.data.summary
        const backfillText = basis_backfilled > 0 ? `，补写基数 ${basis_backfilled} 条` : ''
        const resList: any[] = Array.isArray(res.data.results) ? res.data.results : []
        if (staleView) {
          if (created > 0 || basis_backfilled > 0) {
            emit('success', { accountId: targetAccountId })
          }
          ElMessage.success(`原账户(${targetAccountId})导入完成：成功 ${created} 条，跳过重复 ${duplicate_skipped} 条${backfillText}，失败 ${errors} 条`)
          return
        }
        const failedRowSet = new Set<RowData>()
        const failedReasons: string[] = []
        const doneRowSet = new Set<RowData>()
        const completedExclusions: ImportTransactionItem[] = []
        submittedRows.forEach((row, idx) => {
          const itemRes = resList[idx]
          if (itemRes?.status === 'error') {
            row._errorMsg = itemRes.message || '导入失败'
            failedRowSet.add(row)
            failedReasons.push(`${row.matched_name || row.stock_name}：${row._errorMsg}`)
          } else {
            row._errorMsg = undefined
            doneRowSet.add(row)
            const doneDbId = itemRes?.id ?? itemRes?.matched_db_id ?? row.matched_db_id ?? null
            const submittedItem = transactions[idx]
            if (submittedItem && !isCapitalFlowType(submittedItem.trans_type)) {
              completedExclusions.push({
                ...submittedItem,
                batch_sig_hash: undefined,
                matched_db_id: doneDbId,
              })
            }
          }
        })
        if (failedRowSet.size > 0 || errors > 0) {
          if (created > 0 || basis_backfilled > 0) {
            emit('success', { accountId: targetAccountId })
          }
          if (completedExclusions.length > 0) {
            previewDuplicates.value = [...previewDuplicates.value, ...completedExclusions]
          }
          rows.value = rows.value.filter(r => !doneRowSet.has(r))
          const reasonSummary = failedReasons.length > 0 ? `：${failedReasons.join('；')}` : ''
          ElMessage.error(
            `导入未全部完成（成功 ${created} 条，跳过 ${duplicate_skipped} 条${backfillText}，失败 ${errors} 条）${reasonSummary}`
          )
          return
        }
        const warnings = resList
          .map((r: any) => r?.warning)
          .filter((w: any): w is string => typeof w === 'string' && w.length > 0)
        if (warnings.length > 0) {
          ElMessage.warning(`导入完成（成功 ${created} 条，跳过 ${duplicate_skipped} 条${backfillText}），请核对：${warnings.join('；')}`)
        } else {
          ElMessage.success(`导入完成：成功 ${created} 条，跳过重复 ${duplicate_skipped} 条${backfillText}，失败 ${errors} 条`)
        }
        emit('success', { accountId: targetAccountId })
        resetUpload()
        importing.value = false
        emit('completed')
      }
    } catch (e: any) {
      const rawDetail = e?.response?.data?.detail
      const detailText = typeof rawDetail === 'string'
        ? rawDetail
        : (rawDetail?.message || '导入失败')
      ElMessage.error(detailText)
    }
  } finally {
    importing.value = false
  }
}

function resetUpload() {
  parseReqId++
  parsing.value = false
  parseResult.value = false
  parsedAccountId.value = ''
  rows.value = []
  previewDuplicates.value = []
  previewId.value = undefined
  selectedFile.value = null
  yearExplicit.value = false
  detectedYear.value = null
  appliedYear.value = undefined
  detectedAccount.value = null
  accountMismatch.value = false
}

defineExpose({
  selectedFile,
  selectedYear,
  yearExplicit,
  selectedAccountId,
  parsedAccountId,
  parsing,
  importing,
  parseResult,
  rows,
  previewDuplicates,
  previewId,
  detectedYear,
  appliedYear,
  detectedAccount,
  accountMismatch,
  liveSummary,
  checkedValid,
  doParse,
  doImport,
  resetUpload,
  switchToDetectedAccount,
  syncDuplicateBasisPromotion,
  removeRow,
  applyStockSelect,
  applyAmbiguousSelect,
  focusPasteZone,
  handlePaste,
})
</script>

<style scoped>
.upload-section {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.paste-zone {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 40px 24px;
  border: 2px dashed var(--border-color);
  border-radius: 12px;
  cursor: pointer;
  outline: none;
  transition: border-color 0.2s, background 0.2s;
  background: rgba(255,255,255,0.02);
  min-height: 160px;
}

.paste-zone--focused {
  border-color: var(--primary-color);
  background: rgba(var(--primary-rgb, 64,158,255), 0.06);
  box-shadow: 0 0 0 3px rgba(var(--primary-rgb, 64,158,255), 0.15);
}

.paste-zone--ready {
  border-color: var(--success-color);
  background: rgba(var(--success-rgb, 103,194,58), 0.05);
}

.paste-icon {
  color: var(--text-muted);
  transition: color 0.2s;
}
.paste-zone--focused .paste-icon { color: var(--primary-color); }
.paste-icon--ok { color: var(--success-color) !important; }

.paste-title {
  font-size: 15px;
  font-weight: 500;
  color: var(--text-color);
  margin: 0;
}
.paste-title--ok { color: var(--success-color); }

.paste-hint {
  font-size: 13px;
  color: var(--text-secondary);
  margin: 0;
  text-align: center;
}

kbd {
  background: rgba(255,255,255,0.12);
  border: 1px solid var(--border-color);
  border-radius: 4px;
  padding: 1px 6px;
  font-size: 12px;
  font-family: monospace;
}

.parse-options {
  padding: 0 4px;
}

.hidden-file-input {
  display: none;
}

.parse-btn-row {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  padding: 0 4px;
}

.mismatch-banner {
  margin-bottom: 10px;
}

.mismatch-actions {
  margin-top: 6px;
}

.summary-bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 0 12px;
  flex-wrap: wrap;
}

.summary-spacer {
  flex: 1;
}

.preview-table {
  width: 100%;
}

:deep(.row-duplicate td) {
  background-color: rgba(255, 59, 48, 0.06) !important;
  opacity: 0.6;
}

:deep(.row-warn td) {
  background-color: rgba(255, 159, 10, 0.06) !important;
}

.stock-matched {
  display: flex;
  align-items: center;
  gap: 6px;
}

.stock-code {
  font-size: 12px;
  color: var(--text-secondary);
  font-family: monospace;
}

.stock-name {
  font-size: 13px;
  color: var(--text-color);
}

.stock-unmatched, .stock-ambiguous {
  width: 100%;
}

.unmatched-hint {
  display: flex;
  flex-direction: column;
  gap: 1px;
  margin-bottom: 4px;
}

.unmatched-label {
  font-size: 12px;
  color: var(--el-color-warning);
  font-weight: 500;
}

.unmatched-tip {
  font-size: 11px;
  color: var(--text-secondary);
}

.cand-name {
  margin-left: 8px;
  font-size: 13px;
}

.cand-ind {
  margin-left: 8px;
  font-size: 11px;
  color: var(--text-secondary);
}

.tax-basis-cell {
  display: flex;
  align-items: center;
  gap: 4px;
  margin-top: 4px;
}

.basis-label {
  font-size: 11px;
  color: var(--text-secondary);
}

.row-error-wrap {
  display: flex;
  flex-direction: column;
  gap: 2px;
  align-items: center;
}

.row-error-msg {
  font-size: 11px;
  color: var(--el-color-danger);
  line-height: 1.3;
}

:deep(.preview-table .el-scrollbar__wrap),
:deep(.preview-table .el-scrollbar__view),
:deep(.preview-table .el-table__body-wrapper .el-scrollbar) {
  overflow: visible !important;
}

:deep(.field-invalid .el-input__wrapper) {
  box-shadow: 0 0 0 1px var(--el-color-danger) inset !important;
}

.text-muted {
  color: var(--text-muted);
  font-size: 12px;
}

.panel-footer {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-top: 14px;
  flex-wrap: wrap;
}

.panel-fee-tip {
  font-size: 12px;
  color: var(--text-secondary);
}

.panel-footer-actions {
  display: flex;
  justify-content: flex-end;
  gap: 10px;
}
</style>

<style>
.dup-confirm-box .el-message-box__message {
  white-space: pre-line;
  font-size: 13px;
  line-height: 1.8;
}
</style>
