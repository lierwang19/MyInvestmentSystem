<template>
  <div class="ic-page">

    <!-- 隐藏原生文件选择器（消除 el-upload 包装导致的高度对齐偏差） -->
    <input
      ref="inconFileInput"
      type="file"
      accept=".dat"
      style="display: none"
      @change="onInconFileChange"
    />

    <!-- ── 顶栏中间插槽：页面简述 ── -->
    <Teleport to="#header-center-slot" v-if="headerCenterReady">
      <span class="ic-topbar-desc">A股行业分类基础数据 · 影响持仓分析中的锚定 PB 计算</span>
    </Teleport>

    <!-- ── 顶栏右上角插槽：统一全站 .action-bar 操作按钮 ── -->
    <Teleport to="#header-right-slot" v-if="headerRightReady">
      <div class="action-bar ic-header-actions">
        <button type="button" class="action-btn" :disabled="isBusy" @click="openInconPicker">
          {{ uploading ? '上传中…' : '上传 incon.dat' }}
        </button>
        <button type="button" class="action-btn" :disabled="isBusy" @click="pullFromWindows">
          {{ pullingWindows ? pullStageLabel : '从 Windows 拉取并同步' }}
        </button>
        <button type="button" class="action-btn action-btn--primary" :disabled="isBusy" @click="syncIndustry">
          {{ syncing ? '同步中…' : '同步行业分类' }}
        </button>
      </div>
    </Teleport>

    <!-- 兜底：脱离 App.vue 单独挂载时仍保留操作栏 -->
    <div v-if="!headerRightReady" class="dc-header">
      <div>
        <p class="dc-desc">A股行业分类基础数据，影响持仓分析中的锚定 PB 计算。</p>
      </div>
      <div class="action-bar ic-header-actions">
        <button type="button" class="action-btn" :disabled="isBusy" @click="openInconPicker">
          {{ uploading ? '上传中…' : '上传 incon.dat' }}
        </button>
        <button type="button" class="action-btn" :disabled="isBusy" @click="pullFromWindows">
          {{ pullingWindows ? pullStageLabel : '从 Windows 拉取并同步' }}
        </button>
        <button type="button" class="action-btn action-btn--primary" :disabled="isBusy" @click="syncIndustry">
          {{ syncing ? '同步中…' : '同步行业分类' }}
        </button>
      </div>
    </div>

    <!-- incon.dat / builtin dict status bar -->
    <div class="incon-bar" :class="(inconStatus.exists || inconStatus.builtin_exists) ? 'is-ok' : 'is-warn'">
      <span class="incon-dot"></span>
      <span v-if="inconStatus.exists">
        行业映射文件 incon.dat 已就绪
        <template v-if="inconStatus.source">（{{ inconSourceLabel }}）</template>
        &nbsp;·&nbsp; {{ inconStatus.size_kb }} KB &nbsp;·&nbsp; {{ inconStatus.modified }}
        <template v-if="inconStatus.rshy_counts">
          &nbsp;·&nbsp; #TDXRSHY (L1={{ inconStatus.rshy_counts.l1 }} / L2={{ inconStatus.rshy_counts.l2 }} / L3={{ inconStatus.rshy_counts.l3 }})
        </template>
        <template v-if="inconStatus.tdxhy_cfg?.exists">
          &nbsp;·&nbsp; 本地缓存 tdxhy.cfg
          <template v-if="inconStatus.tdxhy_cfg.row_count">（{{ inconStatus.tdxhy_cfg.row_count }} 条）</template>
          <template v-else>（{{ inconStatus.tdxhy_cfg.size_kb }} KB）</template>
        </template>
        <template v-if="inconStatus.overrides_count">
          &nbsp;·&nbsp; 用户确认补充 {{ inconStatus.overrides_count }} 条
        </template>
      </span>
      <span v-else-if="inconStatus.builtin_exists">
        已启用内置通达信 #TDXRSHY 字典
        <template v-if="inconStatus.builtin_counts">
          （L1={{ inconStatus.builtin_counts.l1 }} / L2={{ inconStatus.builtin_counts.l2 }} / L3={{ inconStatus.builtin_counts.l3 }}）
        </template>
        <template v-if="inconStatus.overrides_count">
          · 补充 {{ inconStatus.overrides_count }} 条
        </template>
        &nbsp;·&nbsp; 可直接同步，也可上传新版 incon.dat 或从 Windows 拉取
      </span>
      <span v-else>未找到内置字典且 incon.dat 未上传，请先上传或从 Windows 拉取 incon.dat</span>
      <span class="incon-bar-actions">
        <span v-if="inconStatus.configured_client_dir" class="incon-dir-tag" :title="inconStatus.configured_client_dir">
          目录: {{ inconStatus.configured_client_dir }}
        </span>
        <button type="button" class="incon-dir-btn" :disabled="isBusy" @click="openTdxDirDialog">
          设置通达信目录
        </button>
      </span>
    </div>

    <!-- 设置本机通达信目录弹窗 -->
    <el-dialog
      v-model="tdxDirDialogVisible"
      title="设置本机通达信目录（免上传自动同步）"
      width="520px"
      destroy-on-close
      @closed="onTdxDirDialogClosed"
    >
      <p class="tdx-dir-hint">
        填写本机通达信安装根目录（包含 <code>incon.dat</code> 的文件夹，例如 <code>D:\new_tdx</code>）。
        设置一次后，点击「从 Windows 拉取并同步」即可直接读取最新的 <code>incon.dat</code> 与 <code>tdxhy.cfg</code>，无需每次手动上传。
      </p>
      <p v-if="inconStatus.platform === 'darwin'" class="tdx-dir-hint is-warn">
        macOS 提示：macOS 无法直接运行通达信客户端。推荐在 Finder 按 <code>Cmd + K</code> 通过 SMB 挂载局域网 Windows 的通达信共享目录（如 <code>/Volumes/new_tdx</code>），再点下方「选择文件夹...」选中即可自动同步；也可配置与局域网 Windows 主机的 SSH 隧道（<code>TDX_WINDOWS_HOST</code>），或直接手动上传 <code>incon.dat</code>。
      </p>
      <p v-if="inconStatus.in_container" class="tdx-dir-hint is-warn">
        当前运行在 Docker 容器内：如需免上传，除在此保存路径外，还需在 <code>.env</code> 中配置 <code>TDX_CLIENT_DIR</code> 挂载该目录，或改用桌面安装包版本。
      </p>
      <div class="tdx-dir-input-row">
        <el-input
          v-model="tdxDirInput"
          placeholder="例如：D:\new_tdx 或 C:\tdx（留空可清除设置）"
          clearable
          @input="onTdxDirManualEdit"
          @clear="onTdxDirManualEdit"
        />
        <el-button
          v-if="!inconStatus.in_container && inconStatus.can_pick_local_dir !== false"
          :loading="browsingTdxDir"
          :disabled="savingTdxDir"
          @click="browseTdxDir"
        >
          选择文件夹...
        </el-button>
      </div>
      <p v-if="tdxDirProbeHint" class="tdx-dir-hint" :class="{ 'is-warn': !tdxDirProbeOk }">
        {{ tdxDirProbeHint }}
      </p>
      <template #footer>
        <el-button @click="tdxDirDialogVisible = false">取消</el-button>
        <el-button :loading="savingTdxDir" :disabled="browsingTdxDir" @click="saveTdxDir(false)">仅保存</el-button>
        <el-button type="primary" :loading="savingTdxDir" :disabled="browsingTdxDir" @click="saveTdxDir(true)">保存并立即同步</el-button>
      </template>
    </el-dialog>

    <!-- 市场全集对齐诊断提示卡 -->
    <div v-if="marketAlignment?.available && !marketAlignment.aligned" class="sync-alert-card is-warn">
      <div class="sync-alert-head">
        <div>
          <strong>
            检测到行业库（{{ marketAlignment.industry_count }} 只）与最新交易日 {{ marketAlignment.latest_trade_date }} 在市 A 股（{{ marketAlignment.market_active_count }} 只）不一致
          </strong>
          <span class="sync-alert-sub">
            待补行业新股 {{ marketAlignment.missing_new_count }} 只 ·
            已退市/摘牌待清理 {{ marketAlignment.stale_delisted_count }} 只 ·
            行情与财务并集显示 {{ marketAlignment.data_center_union_count }} 只
          </span>
        </div>
        <div class="sync-alert-actions">
          <button type="button" class="action-btn" @click="showAlignmentDetail = !showAlignmentDetail">
            {{ showAlignmentDetail ? '收起差异明细' : '查看差异明细' }}
          </button>
          <button type="button" class="action-btn action-btn--primary" :disabled="isBusy" @click="pullFromWindows">
            {{ pullingWindows ? pullStageLabel : '从 Windows 拉取并同步' }}
          </button>
        </div>
      </div>
      <div v-if="showAlignmentDetail" class="alignment-detail">
        <div v-if="marketAlignment.missing_new_samples?.length" class="alignment-group">
          <div class="alignment-group-title">待补行业新股（{{ marketAlignment.missing_new_count }} 只）：</div>
          <div class="alignment-tags">
            <span v-for="s in marketAlignment.missing_new_samples" :key="s.ts_code" class="alignment-chip is-add">
              {{ s.ts_code }} {{ s.name }}
            </span>
          </div>
        </div>
        <div v-if="marketAlignment.stale_delisted_samples?.length" class="alignment-group">
          <div class="alignment-group-title">已退市/摘牌待清理（{{ marketAlignment.stale_delisted_count }} 只）：</div>
          <div class="alignment-tags">
            <span v-for="s in marketAlignment.stale_delisted_samples" :key="s.ts_code" class="alignment-chip is-del">
              {{ s.ts_code }} {{ s.name }}
            </span>
          </div>
        </div>
      </div>
    </div>

    <div v-else-if="marketAlignment?.available && marketAlignment.aligned" class="sync-alert-card is-aligned">
      <div class="sync-alert-head">
        <div>
          <strong>已与 {{ marketAlignment.latest_trade_date }} 在市 A 股 {{ marketAlignment.market_active_count }} 只完全对齐</strong>
          <span v-if="marketAlignment.pending_ipo_count > 0" class="sync-alert-sub">
            （另含已预收录待上市新股 {{ marketAlignment.pending_ipo_count }} 只）
          </span>
        </div>
      </div>
    </div>

    <!-- 未知 X 编码待确认提示卡 -->
    <div v-if="unknownCodes.length > 0" class="sync-alert-card is-warn">
      <div class="sync-alert-head">
        <div>
          <strong>发现 {{ unknownCodes.length }} 个未识别的通达信 X 行业编码</strong>
          <span class="sync-alert-sub">请根据成分股确认行业名称（保存后自动回填），或直接上传新版 incon.dat</span>
        </div>
        <button type="button" class="action-btn action-btn--primary" :disabled="confirmingUnknowns" @click="submitUnknownConfirm">
          {{ confirmingUnknowns ? '保存中…' : '确认保存并重新同步' }}
        </button>
      </div>
      <div class="unknown-list">
        <div v-for="u in unknownCodes" :key="u.code" class="unknown-row">
          <div class="unknown-meta">
            <span class="mono-code">{{ u.code }}</span>
            <span class="level-pill">{{ u.level.toUpperCase() }}</span>
            <span v-if="u.parent_l1 || u.parent_l2" class="unknown-parent">
              上级: {{ [u.parent_l1, u.parent_l2].filter(Boolean).join(' / ') }}
            </span>
            <span class="unknown-samples">
              {{ u.stock_count }} 只 · 样例:
              {{ u.sample_stocks.map((s: any) => `${s.name}(${s.ts_code})`).join('、') }}
            </span>
          </div>
          <el-input
            v-model="unknownNameInputs[u.code]"
            size="small"
            placeholder="输入通达信行业名称"
            class="unknown-input"
          />
        </div>
      </div>
    </div>

    <!-- 最近一次同步的个股变更提示 -->
    <div
      v-if="syncReport.exists && (syncReport.added_count > 0 || syncReport.removed_count > 0 || syncReport.changed_count > 0)"
      class="sync-alert-card is-info"
    >
      <div class="sync-alert-head">
        <div>
          <strong>
            最近同步：新增 {{ syncReport.added_count }} 只 · 清理退市 {{ syncReport.removed_count }} 只 · 行业变更 {{ syncReport.changed_count }} 只
          </strong>
          <span v-if="heldChangeCount > 0 || watchChangeCount > 0" class="sync-alert-sub">
            （含持仓 {{ heldChangeCount }} 只 / 自选 {{ watchChangeCount }} 只）
          </span>
          <span v-else-if="syncReport.synced_at" class="sync-alert-sub">
            · {{ syncReport.synced_at }}
          </span>
        </div>
        <el-button size="small" text @click="showChangesDetail = !showChangesDetail">
          {{ showChangesDetail ? '收起明细' : '查看变更明细' }}
        </el-button>
      </div>
      <div v-if="showChangesDetail" class="sync-detail-wrap">
        <div v-if="addedStocks.length > 0" class="alignment-group">
          <div class="alignment-group-title">本次新增（{{ syncReport.added_count }} 只）：</div>
          <div class="alignment-tags">
            <span v-for="s in addedStocks" :key="s.ts_code" class="alignment-chip is-add">
              {{ s.ts_code }} {{ s.name }}{{ s.tdx_l1 ? ` (${s.tdx_l1})` : '' }}
            </span>
          </div>
        </div>
        <div v-if="removedStocks.length > 0" class="alignment-group">
          <div class="alignment-group-title">本次清理退市（{{ syncReport.removed_count }} 只）：</div>
          <div class="alignment-tags">
            <span v-for="s in removedStocks" :key="s.ts_code" class="alignment-chip is-del">
              {{ s.ts_code }} {{ s.name }}
            </span>
          </div>
        </div>
        <el-table v-if="industryChanges.length > 0" :data="industryChanges" size="small" max-height="260" style="margin-top: 8px">
          <el-table-column prop="ts_code" label="代码" width="105" />
          <el-table-column label="名称" width="130">
            <template #default="{ row }">
              <span>{{ row.name }}</span>
              <span v-if="row.in_holdings" class="chg-badge chg-held">持仓</span>
              <span v-if="row.in_watchlist" class="chg-badge chg-watch">自选</span>
            </template>
          </el-table-column>
          <el-table-column label="原行业">
            <template #default="{ row }">
              <span class="text-dim">{{ [row.old_l1, row.old_l2, row.old_l3].filter(Boolean).join(' / ') || '—' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="新行业">
            <template #default="{ row }">
              <span>{{ [row.new_l1, row.new_l2, row.new_l3].filter(Boolean).join(' / ') || '—' }}</span>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <!-- Stats cards -->
    <div class="stats-grid" v-if="totalAll > 0">
      <div class="stat-card">
        <div class="stat-label">全市场</div>
        <div class="stat-value">{{ totalAll.toLocaleString() }}<small>只</small></div>
      </div>
      <div class="stat-card">
        <div class="stat-label">一级行业</div>
        <div class="stat-value">{{ Object.keys(l1Counts).length }}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">二级行业</div>
        <div class="stat-value">{{ Object.keys(l2Counts).length }}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">最后同步</div>
        <div class="stat-value mono-sm">{{ lastSyncTime || '—' }}</div>
      </div>
    </div>

    <!-- Filter bar -->
    <div class="filter-bar">
      <div class="search-wrap">
        <svg class="search-icon" viewBox="0 0 16 16" fill="none">
          <circle cx="6.5" cy="6.5" r="4.5" stroke="currentColor" stroke-width="1.3"/>
          <path d="M10 10l3.5 3.5" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>
        </svg>
        <input v-model="searchText" class="filter-input" placeholder="代码 / 名称 / 拼音首字母 (如 payh)" @input="onSearch" />
      </div>
      <el-select v-model="selectedL1" placeholder="一级行业" clearable style="width: 156px" @change="onL1Change">
        <el-option v-for="(count, name) in sortedL1Counts" :key="name" :label="`${name} (${count})`" :value="name" />
      </el-select>
      <el-select v-model="selectedL2" placeholder="二级行业" clearable style="width: 164px" @change="onSearch">
        <el-option v-for="(count, name) in filteredL2Counts" :key="name" :label="`${name} (${count})`" :value="name" />
      </el-select>
      <span class="filter-result" v-if="searchText || selectedL1 || selectedL2">{{ total }} 只</span>
    </div>

    <!-- Table -->
    <el-table :data="tableData" v-loading="loading" class="ic-table" style="width: 100%" size="small">
      <el-table-column prop="ts_code" label="代码" width="110" fixed>
        <template #default="{ row }">
          <span class="mono-code">{{ row.ts_code }}</span>
        </template>
      </el-table-column>
      <el-table-column prop="name" label="名称" width="110" />
      <el-table-column prop="tdx_l1" label="一级行业" width="130">
        <template #default="{ row }">
          <span v-if="row.tdx_l1" class="ind-tag ind-l1">{{ row.tdx_l1 }}</span>
          <span v-else class="text-dim">—</span>
        </template>
      </el-table-column>
      <el-table-column prop="tdx_l2" label="二级行业" width="150">
        <template #default="{ row }">
          <span v-if="row.tdx_l2" class="ind-tag ind-l2">{{ row.tdx_l2 }}</span>
          <span v-else class="text-dim">—</span>
        </template>
      </el-table-column>
      <el-table-column prop="tdx_l3" label="细分行业" width="160">
        <template #default="{ row }">
          <span v-if="row.tdx_l3" class="ind-tag ind-l3">{{ row.tdx_l3 }}</span>
          <span v-else class="text-dim">—</span>
        </template>
      </el-table-column>
      <el-table-column prop="list_date" label="上市日期" width="110" />
      <el-table-column label="交易所" width="80" align="center">
        <template #default="{ row }">
          <span class="exch-badge" :class="row.ts_code?.endsWith('.SH') ? 'sh' : 'sz'">
            {{ row.ts_code?.endsWith('.SH') ? 'SH' : row.ts_code?.endsWith('.SZ') ? 'SZ' : '' }}
          </span>
        </template>
      </el-table-column>
    </el-table>

    <!-- Pagination -->
    <div class="pagination-row">
      <el-pagination
        v-model:current-page="page"
        :page-size="pageSize"
        :total="total"
        layout="total, prev, pager, next"
        @current-change="fetchData"
      />
    </div>

    <!-- Industry distribution -->
    <div class="dist-section" v-if="Object.keys(l1Counts).length > 0">
      <div class="dist-header">
        <span class="dist-title">一级行业分布</span>
        <span class="dist-hint">点击筛选</span>
      </div>
      <div class="dist-grid">
        <div
          v-for="(count, name) in sortedL1Counts"
          :key="name"
          class="dist-item"
          :class="{ active: selectedL1 === String(name) }"
          @click="toggleL1(String(name))"
        >
          <div class="dist-row">
            <span class="dist-name">{{ name }}</span>
            <span class="dist-count">{{ count }}</span>
          </div>
          <div class="dist-bar">
            <div class="dist-fill"
              :style="{ width: Math.min(Number(count) / Math.max(...Object.values(l1Counts).map(Number)) * 100, 100) + '%' }">
            </div>
          </div>
        </div>
      </div>
    </div>

  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import api from '../api'
import { systemService } from '../services/system'

const headerCenterReady = ref(false)
const headerRightReady = ref(false)
const inconFileInput = ref<HTMLInputElement | null>(null)

const loading = ref(false)
const syncing = ref(false)
const uploading = ref(false)
const pullingWindows = ref(false)
const pullStage = ref('')
const confirmingUnknowns = ref(false)
const showChangesDetail = ref(false)
const showAlignmentDetail = ref(false)

const isBusy = computed(() => uploading.value || pullingWindows.value || syncing.value)
const pullStageLabel = computed(() => {
  if (pullStage.value === 'pulling_windows') return 'Windows 拉取中...'
  if (pullStage.value === 'syncing_industry') return '同步行业中...'
  return '拉取同步中...'
})

const inconStatus = ref<{
  exists: boolean
  size_kb?: number
  modified?: string
  source?: string | null
  client_dir?: string | null
  configured_client_dir?: string
  in_container?: boolean
  platform?: string
  windows_pull_configured?: boolean
  can_pick_local_dir?: boolean
  rshy_counts?: { l1: number; l2: number; l3: number } | null
  tdxhy_cfg?: { exists: boolean; size_kb?: number; modified?: string; row_count?: number | null }
  builtin_exists?: boolean
  builtin_counts?: { l1: number; l2: number; l3: number }
  overrides_count?: number
}>({ exists: false })

const tdxDirDialogVisible = ref(false)
const tdxDirInput = ref('')
const savingTdxDir = ref(false)
const browsingTdxDir = ref(false)
const tdxDirProbeHint = ref('')
const tdxDirProbeOk = ref(true)
let tdxDirBrowseSeq = 0

const openTdxDirDialog = () => {
  tdxDirBrowseSeq += 1
  tdxDirInput.value = inconStatus.value.configured_client_dir || ''
  tdxDirProbeHint.value = ''
  tdxDirProbeOk.value = true
  tdxDirDialogVisible.value = true
}

const onTdxDirDialogClosed = () => {
  tdxDirBrowseSeq += 1
  browsingTdxDir.value = false
  tdxDirProbeHint.value = ''
}

const onTdxDirManualEdit = () => {
  tdxDirBrowseSeq += 1
  browsingTdxDir.value = false
  tdxDirProbeHint.value = ''
}

const browseTdxDir = async () => {
  if (browsingTdxDir.value) return
  const seq = ++tdxDirBrowseSeq
  browsingTdxDir.value = true
  try {
    const res = await systemService.browseTdxClientDir(tdxDirInput.value.trim())
    if (seq !== tdxDirBrowseSeq || !tdxDirDialogVisible.value) return
    const d = res.data
    if (d.cancelled || !d.client_dir) return
    tdxDirInput.value = d.client_dir
    if (d.incon_found) {
      tdxDirProbeOk.value = true
      tdxDirProbeHint.value = d.tdxhy_found
        ? '已检测到 incon.dat 与 tdxhy.cfg，可直接保存并同步。'
        : '已检测到 incon.dat（未检测到 tdxhy.cfg，将仅使用 incon.dat）。'
    } else {
      tdxDirProbeOk.value = false
      tdxDirProbeHint.value = '暂未在该目录下检测到 incon.dat，请确认选择的是通达信安装根目录。'
    }
  } catch (e: any) {
    if (seq !== tdxDirBrowseSeq || !tdxDirDialogVisible.value) return
    ElMessage.error('打开目录选择框失败: ' + (e?.response?.data?.detail || e.message || '未知错误'))
  } finally {
    if (seq === tdxDirBrowseSeq) {
      browsingTdxDir.value = false
    }
  }
}

const saveTdxDir = async (andSync: boolean) => {
  if (browsingTdxDir.value) return
  savingTdxDir.value = true
  try {
    const res = await systemService.saveTdxClientDir(tdxDirInput.value.trim())
    const d = res.data
    ElMessage.success(d.message || '通达信目录已保存')
    tdxDirDialogVisible.value = false
    await fetchInconStatus()
    if (andSync && tdxDirInput.value.trim()) {
      await pullFromWindows()
    }
  } catch (e: any) {
    ElMessage.error('保存失败: ' + (e?.response?.data?.detail || e.message || '未知错误'))
  } finally {
    savingTdxDir.value = false
  }
}

const inconSourceLabel = computed(() => {
  if (inconStatus.value.source === 'local_mount') return '本机通达信目录'
  if (inconStatus.value.source === 'windows_auto') return 'Windows 自动拉取'
  if (inconStatus.value.source === 'manual_upload') return '手动上传'
  return ''
})

const marketAlignment = ref<{
  available: boolean
  latest_trade_date?: string
  synced_at?: string
  industry_count?: number
  market_active_count?: number
  data_center_union_count?: number
  aligned?: boolean
  missing_new_count: number
  missing_new_samples?: Array<{ ts_code: string; name: string }>
  stale_delisted_count: number
  stale_delisted_samples?: Array<{ ts_code: string; name: string }>
  pending_ipo_count: number
  pending_ipo_samples?: Array<{ ts_code: string; name: string }>
} | null>(null)

const syncReport = ref<{
  exists: boolean
  synced_at?: string
  roster_source?: string | null
  dict_sources?: string[]
  added_count: number
  added_stocks?: Array<{ ts_code: string; name: string; tdx_l1?: string; tdx_l2?: string }>
  removed_count: number
  removed_stocks?: Array<{ ts_code: string; name: string; tdx_l1?: string; tdx_l2?: string }>
  changed_count: number
  changes: any[]
  unknown_codes: any[]
}>({
  exists: false,
  added_count: 0,
  added_stocks: [],
  removed_count: 0,
  removed_stocks: [],
  changed_count: 0,
  changes: [],
  unknown_codes: [],
})
const unknownNameInputs = ref<Record<string, string>>({})

const unknownCodes = computed(() => syncReport.value.unknown_codes || [])
const industryChanges = computed(() => syncReport.value.changes || [])
const addedStocks = computed(() => syncReport.value.added_stocks || [])
const removedStocks = computed(() => syncReport.value.removed_stocks || [])
const heldChangeCount = computed(() => industryChanges.value.filter((c: any) => c.in_holdings).length)
const watchChangeCount = computed(() => industryChanges.value.filter((c: any) => c.in_watchlist).length)
const tableData = ref<any[]>([])
const total = ref(0)
const totalAll = ref(0)
const page = ref(1)
const pageSize = ref(100)
const searchText = ref('')
const selectedL1 = ref('')
const selectedL2 = ref('')
const l1Counts = ref<Record<string, number>>({})
const l2Counts = ref<Record<string, number>>({})
const lastSyncTime = ref('')

const filteredL2Counts = computed(() => l2Counts.value)

const sortedL1Counts = computed(() => {
  const entries = Object.entries(l1Counts.value)
  entries.sort((a, b) => (b[1] as number) - (a[1] as number))
  return Object.fromEntries(entries)
})

let searchTimer: any = null
const onSearch = () => {
  clearTimeout(searchTimer)
  searchTimer = setTimeout(() => {
    page.value = 1
    fetchData()
  }, 300)
}

const onL1Change = () => {
  selectedL2.value = ''
  page.value = 1
  fetchData()
}

const toggleL1 = (name: string) => {
  selectedL1.value = selectedL1.value === name ? '' : name
  selectedL2.value = ''
  page.value = 1
  fetchData()
}

const fetchData = async () => {
  loading.value = true
  try {
    const res = await api.get('/api/system/industry', {
      params: {
        page: page.value,
        page_size: pageSize.value,
        search: searchText.value,
        l1: selectedL1.value,
        l2: selectedL2.value,
      }
    })
    const d = res.data
    if (d.market_alignment) {
      marketAlignment.value = d.market_alignment
    }
    if (d.synced_at) {
      lastSyncTime.value = d.synced_at
    }
    if (d.status === 'warning') {
      ElMessage.warning(d.message)
      tableData.value = []
      total.value = 0
      return
    }
    tableData.value = d.data || []
    total.value = d.total || 0
    totalAll.value = d.total_all || d.total || 0
    l1Counts.value = d.l1_counts || {}
    l2Counts.value = d.l2_counts || {}
  } catch (e) {
    console.error(e)
  } finally {
    loading.value = false
  }
}

let syncTimer: ReturnType<typeof setInterval> | null = null
let pageDisposed = false

const pollUntilSyncDone = async (requestId?: string, successFallbackMsg = '行业分类同步完成') => {
  await new Promise<void>((resolve) => {
    const check = async () => {
      if (pageDisposed) {
        if (syncTimer) {
          clearInterval(syncTimer)
          syncTimer = null
        }
        resolve()
        return
      }
      try {
        const statusRes = await systemService.getSyncIndustryStatus(requestId)
        const state = statusRes.data?.data
        if (state?.stage) {
          pullStage.value = state.stage
        }
        if (state?.status !== 'running') {
          if (syncTimer) {
            clearInterval(syncTimer)
            syncTimer = null
          }
          if (!pageDisposed) {
            if (state?.status === 'error') {
              ElMessage.error(`同步失败: ${state.last_error || state.message || '未知错误'}`)
            } else {
              ElMessage.success(state?.message || successFallbackMsg)
              if (state?.last_run) {
                lastSyncTime.value = state.last_run
              } else {
                lastSyncTime.value = new Date().toLocaleTimeString()
              }
              await Promise.all([fetchData(), fetchSyncReport(), fetchInconStatus()])
            }
          }
          resolve()
        }
      } catch {
        if (syncTimer) {
          clearInterval(syncTimer)
          syncTimer = null
        }
        resolve()
      }
    }
    syncTimer = setInterval(check, 2000)
  })
}

const syncIndustry = async () => {
  syncing.value = true
  try {
    const startRes = await systemService.syncIndustry()
    const startD = startRes.data
    if (startD.status !== 'success') {
      ElMessage.warning(startD.message || '启动失败')
      return
    }
    ElMessage.info('行业分类同步已启动，请稍候...')
    await pollUntilSyncDone()
  } catch (e: any) {
    ElMessage.error('同步失败: ' + e.message)
  } finally {
    syncing.value = false
  }
}

const pullFromWindows = async () => {
  if (
    inconStatus.value.platform === 'darwin' &&
    !inconStatus.value.configured_client_dir &&
    !inconStatus.value.windows_pull_configured
  ) {
    try {
      await ElMessageBox.confirm(
        'macOS 端从 Windows 拉取并同步需要先配置与局域网 Windows 主机的连接：\n' +
          '① 推荐：在 Finder 按 Cmd+K 挂载 Windows 通达信共享目录（SMB），再在「设置通达信目录」中选中该目录；\n' +
          '② 或配置与局域网 Windows 主机的 SSH 隧道连接（TDX_WINDOWS_HOST / SSH 别名 windows）；\n' +
          '③ 也可直接点击「上传 incon.dat」手动更新。',
        'macOS 需先配置 Windows 连接或共享目录',
        {
          confirmButtonText: '去设置目录',
          cancelButtonText: '仍尝试拉取',
          distinguishCancelAndClose: true,
          type: 'info',
        },
      )
      openTdxDirDialog()
      return
    } catch (action) {
      if (action !== 'cancel') {
        return
      }
      // User explicitly chose "仍尝试拉取" (e.g. preconfigured SSH alias `windows`)
    }
  }
  pullingWindows.value = true
  pullStage.value = 'queued'
  try {
    const res = await systemService.pullWindowsIndustry(true)
    const d = res.data
    if (d.status !== 'success') {
      ElMessage.warning(d.message || '发起 Windows 拉取失败')
      return
    }
    const requestId = d.data?.id as string | undefined
    ElMessage.info('已发起从 Windows 拉取并同步，请稍候...')
    await pollUntilSyncDone(requestId, 'Windows 拉取与行业分类同步完成')
  } catch (e: any) {
    ElMessage.error('Windows 拉取失败: ' + (e?.response?.data?.detail || e.message || '未知错误'))
  } finally {
    pullingWindows.value = false
    pullStage.value = ''
  }
}

const fetchInconStatus = async () => {
  try {
    const res = await systemService.getInconStatus()
    inconStatus.value = res.data
  } catch {
    // ignore
  }
}

const fetchSyncReport = async () => {
  try {
    const res = await systemService.getIndustrySyncReport()
    if (res.data?.status === 'success' && res.data.data) {
      syncReport.value = res.data.data
      if (res.data.data.synced_at && !lastSyncTime.value) {
        lastSyncTime.value = res.data.data.synced_at
      }
      const nextInputs: Record<string, string> = {}
      ;(res.data.data.unknown_codes || []).forEach((u: any) => {
        nextInputs[u.code] = unknownNameInputs.value[u.code] || ''
      })
      unknownNameInputs.value = nextInputs
    }
  } catch {
    // ignore
  }
}

const submitUnknownConfirm = async () => {
  const mappings = unknownCodes.value
    .map((u: any) => ({ code: u.code, name: (unknownNameInputs.value[u.code] || '').trim() }))
    .filter((m: { code: string; name: string }) => m.name.length > 0)

  if (!mappings.length) {
    ElMessage.warning('请至少填写一个未知编码的行业名称')
    return
  }
  confirmingUnknowns.value = true
  try {
    const res = await systemService.confirmUnknownIndustryCodes(mappings)
    ElMessage.success(res.data?.message || '已保存确认映射')
    await Promise.all([fetchInconStatus(), fetchSyncReport()])
    await syncIndustry()
  } catch (e: any) {
    ElMessage.error('保存失败: ' + (e?.response?.data?.detail || e.message || '未知错误'))
  } finally {
    confirmingUnknowns.value = false
  }
}

const openInconPicker = () => {
  if (isBusy.value) return
  inconFileInput.value?.click()
}

const onInconFileChange = async (e: Event) => {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (file) {
    await handleInconUpload(file)
  }
}

const handleInconUpload = async (file: File) => {
  uploading.value = true
  try {
    const res = await systemService.uploadIndustryMapping(file, true)
    const d = res.data
    if (d.status === 'success') {
      ElMessage.success(d.message)
      await fetchInconStatus()
      if (d.auto_sync_started) {
        syncing.value = true
        try {
          await pollUntilSyncDone()
        } finally {
          syncing.value = false
        }
      }
    } else if (d.status === 'warning') {
      ElMessage.warning(d.message)
      await fetchInconStatus()
    } else {
      ElMessage.error(d.message || '上传失败')
    }
  } catch (e: any) {
    ElMessage.error('上传失败: ' + e.message)
  } finally {
    uploading.value = false
  }
  return false
}

onMounted(async () => {
  pageDisposed = false
  headerCenterReady.value = !!document.getElementById('header-center-slot')
  headerRightReady.value = !!document.getElementById('header-right-slot')
  await Promise.all([fetchData(), fetchInconStatus(), fetchSyncReport()])
})

onUnmounted(() => {
  pageDisposed = true
  if (syncTimer) {
    clearInterval(syncTimer)
    syncTimer = null
  }
})
</script>

<style scoped>
.ic-page { padding: 0; }

/* ── Topbar & Action Bar（对齐全站 Watchlist / StockPool / HoldingsAnalysis） ── */
.ic-topbar-desc {
  font-size: 12px;
  color: var(--text-muted);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.dc-header {
  display: flex; justify-content: space-between; align-items: center;
  flex-wrap: wrap; gap: 10px;
  margin-bottom: 12px;
}
.dc-title { margin: 0 0 3px; font-size: 18px; font-weight: 700; color: var(--text-color); }
.dc-desc { margin: 0; font-size: 12px; color: var(--text-muted); }
.action-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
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
.action-btn:disabled { opacity: 0.45; cursor: not-allowed; transform: none; }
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
[data-theme="light"] .action-btn--primary:hover:not(:disabled) {
  background: var(--primary-hover, var(--primary-color));
  border-color: transparent;
}
@media (max-width: 1100px) {
  .ic-topbar-desc { display: none; }
}

/* ── incon status ── */
.incon-bar {
  display: flex; align-items: center; gap: 8px;
  padding: 7px 14px; border-radius: 8px;
  font-size: 12px; margin-bottom: 14px;
  border: 1px solid;
  flex-wrap: wrap;
}
.incon-bar.is-ok {
  background: rgba(48,209,88,0.06); border-color: rgba(48,209,88,0.2);
  color: var(--success-color);
}
.sync-alert-card {
  padding: 12px 14px;
  border-radius: 8px;
  margin-bottom: 14px;
  border: 1px solid var(--border-color);
  font-size: 12px;
}
.sync-alert-card.is-warn {
  background: rgba(255, 159, 10, 0.06);
  border-color: rgba(255, 159, 10, 0.25);
}
.sync-alert-card.is-info {
  background: rgba(0, 122, 255, 0.05);
  border-color: rgba(0, 122, 255, 0.2);
}
.sync-alert-card.is-aligned {
  background: rgba(48, 209, 88, 0.05);
  border-color: rgba(48, 209, 88, 0.2);
}
.sync-alert-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}
.sync-alert-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.sync-alert-sub {
  margin-left: 8px;
  color: var(--text-muted);
  font-weight: 400;
}
.alignment-detail,
.sync-detail-wrap {
  margin-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.alignment-group-title {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: 4px;
}
.alignment-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.alignment-chip {
  font-family: 'SF Mono', 'JetBrains Mono', monospace;
  font-size: 11px;
  padding: 2px 7px;
  border-radius: 4px;
  border: 1px solid var(--border-color);
}
.alignment-chip.is-add {
  background: rgba(48, 209, 88, 0.10);
  border-color: rgba(48, 209, 88, 0.25);
  color: var(--success-color);
}
.alignment-chip.is-del {
  background: rgba(255, 59, 48, 0.08);
  border-color: rgba(255, 59, 48, 0.25);
  color: #ff453a;
}
.unknown-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 10px;
}
.unknown-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  padding: 6px 10px;
  border-radius: 6px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
}
.unknown-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  flex: 1;
}
.level-pill {
  font-size: 10px;
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--border-color);
  color: var(--text-secondary);
}
.unknown-parent { color: var(--text-secondary); }
.unknown-samples { color: var(--text-muted); }
.unknown-input { width: 180px; flex-shrink: 0; }
.chg-badge {
  font-size: 10px;
  padding: 1px 4px;
  border-radius: 3px;
  margin-left: 4px;
}
.chg-held { color: var(--primary-color); background: rgba(0, 122, 255, 0.14); }
.chg-watch { color: var(--warning-color); background: rgba(255, 159, 10, 0.15); }
.incon-bar.is-warn {
  background: rgba(255,159,10,0.06); border-color: rgba(255,159,10,0.2);
  color: var(--warning-color);
}
.incon-dot {
  width: 6px; height: 6px; border-radius: 50%;
  background: currentColor; flex-shrink: 0;
}

/* ── Stats grid ── */
.stats-grid {
  display: grid; grid-template-columns: repeat(4, 1fr);
  gap: 10px; margin-bottom: 14px;
}
.stat-card {
  background: rgba(255,255,255,0.03);
  border: 1px solid rgba(255,255,255,0.06);
  border-radius: 10px; padding: 12px 16px;
}
.stat-label {
  font-size: 10px; font-weight: 600; text-transform: uppercase;
  letter-spacing: 0.07em; color: var(--text-muted); margin-bottom: 5px;
}
.stat-value {
  font-size: 20px; font-weight: 700; color: var(--text-color);
  font-variant-numeric: tabular-nums; display: flex; align-items: baseline; gap: 3px;
}
.stat-value small { font-size: 11px; font-weight: 400; color: var(--text-muted); }
.mono-sm {
  font-family: 'SF Mono', 'JetBrains Mono', monospace;
  font-size: 13px !important; font-weight: 500 !important;
}

/* ── Filter bar ── */
.filter-bar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 12px; }
.search-wrap { position: relative; display: flex; align-items: center; }
.search-icon {
  position: absolute; left: 9px; width: 13px; height: 13px;
  color: var(--text-muted); pointer-events: none;
}
.filter-input {
  padding: 6px 10px 6px 30px; border-radius: 8px;
  background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.08);
  color: var(--text-color); font-size: 13px; font-family: inherit;
  width: 220px; outline: none; transition: border-color 0.15s;
}
.filter-input::placeholder { color: var(--text-muted); }
.filter-input:focus { border-color: rgba(10,132,255,0.4); }
.filter-result { font-size: 12px; color: var(--text-muted); }

/* ── Table（表头样式由全局 style.css 统一控制） ── */
.ic-table :deep(.el-table__header th.el-table__cell) {
  border-right: 1px solid var(--border-color) !important;
}
.ic-table :deep(.el-table__body td.el-table__cell) {
  border-bottom-color: var(--border-color) !important;
}
.mono-code {
  font-family: 'SF Mono', 'JetBrains Mono', monospace;
  font-size: 12px; font-weight: 600; letter-spacing: 0.02em;
}
.ind-tag {
  display: inline-block; padding: 1px 7px;
  border-radius: 4px; font-size: 11.5px;
}
.ind-l1 { background: rgba(10,132,255,0.10); color: var(--primary-color); }
.ind-l2 { background: rgba(48,209,88,0.10); color: var(--success-color); }
.ind-l3 { background: rgba(255,255,255,0.06); color: var(--text-secondary); }
.exch-badge {
  display: inline-block; padding: 1px 6px; border-radius: 3px;
  font-size: 10px; font-weight: 700; letter-spacing: 0.04em;
  font-family: 'SF Mono', monospace;
}
.exch-badge.sh { background: rgba(255,59,48,0.10); color: #ff3b30; }
.exch-badge.sz { background: rgba(10,132,255,0.10); color: var(--primary-color); }
.text-dim { color: var(--text-muted); opacity: 0.5; }

/* ── Pagination ── */
.pagination-row { margin-top: 14px; display: flex; justify-content: flex-end; }

/* ── Industry distribution ── */
.dist-section { margin-top: 28px; }
.dist-header { display: flex; align-items: baseline; gap: 10px; margin-bottom: 12px; }
.dist-title {
  font-size: 11px; font-weight: 700; text-transform: uppercase;
  letter-spacing: 0.07em; color: var(--text-muted);
}
.dist-hint { font-size: 11px; color: var(--text-muted); opacity: 0.5; }
.dist-grid {
  display: grid; grid-template-columns: repeat(auto-fill, minmax(176px, 1fr)); gap: 6px;
}
.dist-item {
  padding: 8px 12px; border-radius: 8px;
  background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.06);
  cursor: pointer; transition: all 0.15s;
}
.dist-item:hover { border-color: rgba(10,132,255,0.3); }
.dist-item.active { background: rgba(10,132,255,0.08); border-color: rgba(10,132,255,0.35); }
.dist-row { display: flex; justify-content: space-between; align-items: center; margin-bottom: 5px; }
.dist-name { font-size: 12.5px; color: var(--text-color); }
.dist-count {
  font-size: 12px; font-weight: 700; font-variant-numeric: tabular-nums;
  font-family: 'SF Mono', monospace; color: var(--text-secondary);
}
.dist-bar { height: 2px; border-radius: 1px; background: rgba(255,255,255,0.06); }
.dist-fill { height: 100%; border-radius: 1px; background: var(--primary-color); opacity: 0.5; transition: width 0.4s ease; }
.dist-item.active .dist-fill { opacity: 1; }

/* ── Light theme ── */
[data-theme="light"] .stat-card { background: rgba(0,0,0,0.02); border-color: rgba(0,0,0,0.06); }
[data-theme="light"] .filter-input { background: rgba(0,0,0,0.03); border-color: rgba(0,0,0,0.08); }
[data-theme="light"] .filter-input:focus { border-color: rgba(0,113,227,0.4); }
[data-theme="light"] .dist-item { background: rgba(0,0,0,0.02); border-color: rgba(0,0,0,0.06); }
[data-theme="light"] .dist-item:hover { border-color: rgba(0,113,227,0.3); }
[data-theme="light"] .dist-item.active { background: rgba(0,113,227,0.06); border-color: rgba(0,113,227,0.3); }
[data-theme="light"] .ind-l3 { background: rgba(0,0,0,0.05); color: var(--text-secondary); }

@media (max-width: 768px) {
  .stats-grid { grid-template-columns: repeat(2, 1fr); }
  .filter-input { width: 100%; }
}

.incon-bar-actions {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.incon-dir-tag {
  max-width: 240px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
  opacity: 0.85;
}
.incon-dir-btn {
  padding: 2px 10px;
  border-radius: 6px;
  border: 1px solid currentColor;
  background: transparent;
  color: inherit;
  font-size: 12px;
  cursor: pointer;
}
.incon-dir-btn:hover:not(:disabled) {
  opacity: 0.8;
}
.incon-dir-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.tdx-dir-input-row {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 10px;
}
.tdx-dir-hint {
  margin: 0 0 12px;
  font-size: 13px;
  line-height: 1.6;
  color: var(--text-secondary);
}
.tdx-dir-hint.is-warn {
  color: #d97706;
}
</style>
