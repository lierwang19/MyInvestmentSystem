<template>
  <div class="watchlist-page">

    <!-- ── 顶栏右上角核心统计：Teleport 注入 App.vue 的 #header-right-slot（对齐持仓分析） ── -->
    <Teleport to="#header-right-slot" v-if="headerSlotReady && isRouteActive">
      <div class="wl-top-stats">
        <div class="wl-top-stat">
          <span class="wl-top-label">自选总数</span>
          <span class="wl-top-value">{{ items.length }} <small class="wl-top-unit">只</small></span>
        </div>
        <span class="wl-top-divider"></span>
        <div class="wl-top-stat">
          <span class="wl-top-label">高分 ≥80</span>
          <span class="wl-top-value wl-val-good">{{ quickFilterCounts.high_score }}</span>
        </div>
        <span class="wl-top-divider"></span>
        <div class="wl-top-stat">
          <span class="wl-top-label">低于添加价</span>
          <span class="wl-top-value wl-val-dn">{{ quickFilterCounts.below_added }}</span>
        </div>
      </div>
    </Teleport>

    <!-- ── 单行顶部操作带（对齐持仓分析 .ha-topbar） ── -->
    <div class="wl-topbar">
      <div class="wl-topbar-left">
        <!-- 快捷决策筛选胶囊 -->
        <div class="quick-filter" role="group" aria-label="自选股快捷筛选">
          <button
            v-for="opt in QUICK_FILTER_OPTIONS"
            :key="opt.key"
            type="button"
            class="qf-btn"
            :class="{ 'is-active': quickFilter === opt.key }"
            @click="quickFilter = opt.key"
          >
            {{ opt.label }}
            <span v-if="opt.key !== 'all' && quickFilterCounts[opt.key] > 0" class="qf-count">{{ quickFilterCounts[opt.key] }}</span>
          </button>
        </div>

        <span class="wl-topbar-divider"></span>

        <!-- 表内快速过滤（按 / 快捷键聚焦） -->
        <div class="search-wrap">
          <svg class="search-icon" viewBox="0 0 16 16" fill="none">
            <circle cx="6.5" cy="6.5" r="4.5" stroke="currentColor" stroke-width="1.3"/>
            <path d="M10 10l3.5 3.5" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>
          </svg>
          <input
            ref="filterInputRef"
            v-model="tableFilter"
            class="filter-input"
            placeholder="筛代码 / 名称 / 行业 / 备注…"
          />
          <button v-if="tableFilter" type="button" class="search-clear" @click="tableFilter = ''" aria-label="清空筛选">×</button>
          <kbd v-else class="search-kbd" aria-hidden="true">/</kbd>
        </div>

        <!-- 一级行业筛选标签（点击表格一级行业快捷过滤） -->
        <button
          v-if="industryFilter"
          type="button"
          class="ind-filter-chip"
          @click="industryFilter = ''"
          title="点击取消行业筛选"
        >
          {{ industryFilter }} ×
        </button>

        <span v-if="hasActiveFilter" class="result-count">
          {{ sortedItems.length }} / {{ items.length }} 只
          <button type="button" class="reset-link" @click="resetFilters">重置</button>
        </span>

        <!-- 导入目录说明（悬停可见，不占主页面高度） -->
        <span
          class="basis-info-btn"
          title="平安证券导出目录：D:\Stocks\TDX\T0002\export（可粘贴到文件选择窗口地址栏；其他券商请选择对应安装目录）"
        >ⓘ 导出目录</span>
      </div>

      <div class="wl-topbar-right">
        <!-- 紧凑行情状态徽标 -->
        <span class="live-badge" :class="{ active: isATrading }">
          <span class="live-dot"></span>
          <template v-if="isATrading">A股盘中</template>
          <template v-else>非交易时段</template>
        </span>

        <!-- 搜索添加自选股 -->
        <el-autocomplete
          v-model="searchQuery"
          :fetch-suggestions="fetchSuggestions"
          placeholder="+ 添加自选（代码/名称）"
          :trigger-on-focus="false"
          clearable
          size="small"
          value-key="label"
          @select="handleSelect"
          class="add-search-input"
        >
          <template #default="{ item }">
            <div class="search-item">
              <span class="search-code">{{ item.ts_code }}</span>
              <span class="search-name">{{ item.name }}</span>
              <span class="search-ind">{{ item.industry }}</span>
            </div>
          </template>
        </el-autocomplete>

        <input ref="importInput" type="file" accept=".xls,.xlsx,.txt,.csv,.blk,.ebk" style="display:none" @change="previewImport" />

        <div class="action-bar">
          <el-button
            type="primary"
            size="small"
            :disabled="preparingWlAi || (!wlAiCurrentRunning && sortedItems.length === 0)"
            @click="runWatchlistAiDiagnosis(false)"
          >
            <el-icon v-if="wlAiCurrentRunning" class="is-loading"><Loading /></el-icon>
            <el-icon v-else><MagicStick /></el-icon>
            {{ wlAiCurrentRunning ? `AI 诊断中${wlAiElapsedSec > 0 ? ` (${wlAiElapsedSec}s)` : '…'}` : 'AI 深度诊断' }}
          </el-button>
          <button type="button" class="action-btn" @click="openImportPicker" :disabled="importing">
            {{ importing ? '正在读取…' : '导入证券软件自选股' }}
          </button>
          <button type="button" class="action-btn" @click="loadData" :disabled="loading">刷新</button>
          <button type="button" class="action-btn action-btn--danger" @click="doClearRemoved" v-if="removedCount > 0">
            清理已删除 ({{ removedCount }})
          </button>
        </div>
      </div>
    </div>

    <AiDiagnosisPanel
      title="自选股跟踪 AI 深度诊断（击球区精选 · 清理排雷）"
      :drawer-title="`自选股深度诊断（${wlAiTask.accountId || currentAccountId || '未选账户'}）`"
      :visible="wlAiTask.visible"
      :loading="wlAiLoading"
      :elapsed-sec="wlAiElapsedSec"
      :context-label="wlAiTask.contextLabel"
      :context-stale="wlAiContextStale"
      :expired="aiDiagStore.isExpired(wlAiTask)"
      :error="wlAiTask.error"
      loading-text="正在结合当前自选列表与账户行业分布生成诊断报告，请稍候（通常需 30–90 秒）"
      :result="wlAiTask.result"
      :export-prefix="`自选股AI诊断_${wlAiTask.accountId || currentAccountId || 'all'}`"
      id-prefix="wl-ai"
      @close="aiDiagStore.collapse('watchlist', currentAccountId, wlAiContextKey)"
      @rerun="runWatchlistAiDiagnosis(true)"
    />

    <p class="mobile-table-hint">表格可左右滑动，查看更多数据和操作</p>

    <!-- 首次加载骨架屏 -->
    <div v-if="loading && items.length === 0" class="loading-area">
      <el-skeleton class="table-skeleton" :rows="8" animated />
    </div>

    <!-- ── 玻璃拟态数据表格（对齐持仓分析 .holdings-table-shell） ── -->
    <div v-else-if="items.length > 0" class="wl-table-shell" @wheel="handleTableWheel">
      <el-table
        ref="wlTableRef"
        :data="sortedItems"
        v-loading="loading"
        class="wl-table"
        style="width: 100%"
        :row-class-name="getRowClass"
        @sort-change="handleSortChange"
        @header-dragend="syncTableScroll"
        @row-click="handleRowClick"
        border
      >
        <!-- 股票（固定左侧，合并名称+代码，点击弹出决策与K线/估值窗口） -->
        <el-table-column label="股票" prop="ts_code" width="132" fixed="left" sortable="custom">
          <template #default="{ row }">
            <div
              class="cell-stock cell-stock--clickable"
              title="点击查看K线、估值走势、同行业持仓与建议买量"
              @click.stop="openStockDetail(row)"
            >
              <div class="stk-name-row">
                <span class="stk-name">{{ row.name }}</span>
                <span v-if="heldCodesSet.has(row.ts_code)" class="status-badge badge-held">持仓</span>
              </div>
              <span class="stk-code">{{ row.ts_code }}</span>
            </div>
          </template>
        </el-table-column>

        <!-- 行业（点击 L1 快捷筛选） -->
        <el-table-column label="行业" prop="industry_l1" min-width="96" sortable="custom">
          <template #default="{ row }">
            <div class="cell-ind">
              <span
                class="ind-l1"
                :class="{
                  'ind-clickable': !!row.industry_l1,
                  'ind-active': !!row.industry_l1 && row.industry_l1 === industryFilter,
                }"
                title="点击按该一级行业筛选"
                @click.stop="toggleIndustryFilter(row.industry_l1)"
              >{{ row.industry_l1 || '—' }}</span>
              <span class="ind-l2">{{ row.industry || '—' }}</span>
            </div>
          </template>
        </el-table-column>

        <!-- 1年得分（扁平语义胶囊） -->
        <el-table-column label="1年得分" prop="score" min-width="74" align="center" sortable="custom">
          <template #default="{ row }">
            <span
              v-if="row.score != null"
              class="score-pill"
              :class="scoreClass(row.score)"
              :title="`PB×40% + PE×40% + 距1年低点×20%；行业PB底线锚点 ${row.anchor_pb ?? '—'}`"
            >
              {{ formatScore(row.score) }}
            </span>
            <span v-else class="text-muted" :title="row.score_reason || '评分数据暂不可用'">—</span>
          </template>
        </el-table-column>

        <!-- 3年得分（扁平语义胶囊） -->
        <el-table-column label="3年得分" prop="score_3y" min-width="74" align="center" sortable="custom">
          <template #default="{ row }">
            <span
              v-if="row.score_3y != null"
              class="score-pill"
              :class="scoreClass(row.score_3y)"
              :title="`PB×40% + PE×40% + 距3年低点×20%；行业PB底线锚点 ${row.anchor_pb ?? '—'}`"
            >
              {{ formatScore(row.score_3y) }}
            </span>
            <span v-else class="text-muted" :title="row.score_reason || '3年低点或评分数据暂不可用'">—</span>
          </template>
        </el-table-column>

        <!-- 现价 / 当日实时涨跌 -->
        <el-table-column label="现价/涨跌" min-width="94" align="right" sortable="custom" prop="change_pct">
          <template #header>
            <span title="实时现价及当日涨跌幅">现价/涨跌</span>
          </template>
          <template #default="{ row }">
            <div class="cell-num">
              <span v-if="currentPrice(row) != null" class="num-main">¥{{ currentPrice(row)!.toFixed(2) }}</span>
              <span v-else class="text-muted">—</span>
              <span
                v-if="realtimeChangePct(row) != null"
                class="num-sub"
                :class="realtimeChangePct(row)! > 0 ? 'chg-up' : realtimeChangePct(row)! < 0 ? 'chg-dn' : 'chg-neu'"
              >
                {{ realtimeChangePct(row)! > 0 ? '+' : '' }}{{ realtimeChangePct(row)!.toFixed(2) }}%
              </span>
            </div>
          </template>
        </el-table-column>

        <!-- 添加价（含相对添加价涨跌） / 日期 -->
        <el-table-column label="添加价/日期" prop="added_date" min-width="142" align="right" sortable="custom">
          <template #default="{ row }">
            <div
              class="cell-num"
              :title="row.added_at ? `添加时间：${row.added_at}（北京时间）；价格来源：${row.added_price_source || '—'}` : '历史记录'"
            >
              <span v-if="row.added_price != null" class="num-main-sm added-price-line">
                <span>¥{{ row.added_price.toFixed(2) }}</span><template v-if="addedChangePct(row) != null">&nbsp;&nbsp;<span
                  class="num-sub"
                  :class="addedChangePct(row)! > 0 ? 'chg-up' : addedChangePct(row)! < 0 ? 'chg-dn' : 'chg-neu'"
                >{{ addedChangePct(row)! > 0 ? '+' : '' }}{{ addedChangePct(row)!.toFixed(2) }}%</span></template>
              </span>
              <span v-else class="text-muted">—</span>
              <span class="num-ref">{{ row.added_date || '—' }}</span>
            </div>
          </template>
        </el-table-column>

        <!-- 距1年低 -->
        <el-table-column label="距1年低" min-width="82" sortable="custom" prop="rise_from_1y_low_pct" align="right">
          <template #default="{ row }">
            <div class="cell-num">
              <span
                v-if="row.rise_from_1y_low_pct != null && !isNaN(row.rise_from_1y_low_pct)"
                class="num-main-sm"
                :class="row.rise_from_1y_low_pct > 0 ? 'chg-up' : row.rise_from_1y_low_pct < 0 ? 'chg-dn' : 'chg-neu'"
              >
                {{ row.rise_from_1y_low_pct > 0 ? '+' : '' }}{{ row.rise_from_1y_low_pct.toFixed(1) }}%
              </span>
              <span v-else class="text-muted">—</span>
              <span v-if="row.low_252d != null && Number.isFinite(row.low_252d)" class="num-ref">¥{{ row.low_252d.toFixed(2) }}</span>
            </div>
          </template>
        </el-table-column>

        <!-- 距3年低 -->
        <el-table-column label="距3年低" min-width="82" sortable="custom" prop="rise_from_3y_low_pct" align="right">
          <template #default="{ row }">
            <div class="cell-num">
              <span
                v-if="row.rise_from_3y_low_pct != null && !isNaN(row.rise_from_3y_low_pct)"
                class="num-main-sm"
                :class="row.rise_from_3y_low_pct > 0 ? 'chg-up' : row.rise_from_3y_low_pct < 0 ? 'chg-dn' : 'chg-neu'"
              >
                {{ row.rise_from_3y_low_pct > 0 ? '+' : '' }}{{ row.rise_from_3y_low_pct.toFixed(1) }}%
              </span>
              <span v-else class="text-muted">—</span>
              <span v-if="row.low_756d != null && Number.isFinite(row.low_756d)" class="num-ref">¥{{ row.low_756d.toFixed(2) }}</span>
            </div>
          </template>
        </el-table-column>

        <!-- 距历史低 -->
        <el-table-column label="距历史低" min-width="86" sortable="custom" prop="rise_from_all_low_pct" align="right">
          <template #default="{ row }">
            <div class="cell-num">
              <span
                v-if="row.rise_from_all_low_pct != null && !isNaN(row.rise_from_all_low_pct)"
                class="num-main-sm"
                :class="row.rise_from_all_low_pct > 0 ? 'chg-up' : row.rise_from_all_low_pct < 0 ? 'chg-dn' : 'chg-neu'"
              >
                {{ row.rise_from_all_low_pct > 0 ? '+' : '' }}{{ row.rise_from_all_low_pct.toFixed(1) }}%
              </span>
              <span v-else class="text-muted">—</span>
              <span v-if="row.low_all != null && Number.isFinite(row.low_all)" class="num-ref">¥{{ row.low_all.toFixed(2) }}</span>
            </div>
          </template>
        </el-table-column>

        <!-- PB / 锚点 PB -->
        <el-table-column label="PB/锚" prop="pb" min-width="72" align="right" sortable="custom">
          <template #default="{ row }">
            <div class="cell-num">
              <span v-if="row.pb != null" class="num-main-sm val-highlight">{{ row.pb.toFixed(2) }}</span>
              <span v-else class="text-muted">—</span>
              <span v-if="row.anchor_pb != null" class="num-ref">锚 {{ row.anchor_pb }}</span>
            </div>
          </template>
        </el-table-column>

        <!-- PE_TTM：表头简洁 PE（对齐持仓分析），tooltip 注明完整口径 -->
        <el-table-column label="PE" prop="pe_ttm" min-width="64" align="right" sortable="custom">
          <template #header>
            <span title="PE_TTM 滚动市盈率">PE</span>
          </template>
          <template #default="{ row }">
            <span
              v-if="row.pe_ttm != null"
              class="mono-val"
              :title="row.pe_ttm < 0 ? 'PE_TTM 为负（TTM归母净利润亏损，PE分项计0分）' : ''"
            >{{ row.pe_ttm.toFixed(1) }}</span>
            <span v-else-if="row.pe_is_loss" class="pe-loss-tag" title="TTM归母净利润为负（亏损）">亏损</span>
            <span v-else class="text-muted">—</span>
          </template>
        </el-table-column>

        <!-- ROE_TTM：净资产收益率（PB / PE_TTM × 100%） -->
        <el-table-column label="ROE" prop="roe_ttm" min-width="68" align="right" sortable="custom">
          <template #header>
            <span title="ROE_TTM（%）= PB / PE_TTM × 100，反映净资产造血能力（≥12% 优 / 8~12% 达标 / <8% 偏低）">ROE</span>
          </template>
          <template #default="{ row }">
            <span
              v-if="row.roe_ttm != null"
              class="mono-val"
              :style="{
                color: row.roe_ttm >= 12 ? '#16a34a' : row.roe_ttm < 8 ? '#94a3b8' : '',
                fontWeight: row.roe_ttm >= 12 ? 600 : 400,
              }"
              :title="`ROE_TTM = ${Number(row.roe_ttm).toFixed(1)}%`"
            >{{ Number(row.roe_ttm).toFixed(1) }}%</span>
            <span v-else class="text-muted">—</span>
          </template>
        </el-table-column>

        <!-- 风险（点击弹出与估值选股同款的评分计算细则与风险详情抽屉） -->
        <el-table-column label="风险" prop="risk_level" min-width="60" align="center" sortable="custom">
          <template #default="{ row }">
            <button
              v-if="row.risk_level"
              type="button"
              class="risk-pill risk-pill--clickable"
              :class="`risk-${row.risk_level}`"
              :title="`${riskTooltip(row)}（点击查看评分细则与风险详情）`"
              @click.stop="openRiskDetail(row)"
            >
              {{ row.risk_level === 'low' ? '低' : row.risk_level === 'medium' ? '中' : '高' }}
            </button>
            <button
              v-else
              type="button"
              class="risk-empty-btn"
              title="点击查看评分计算细则与风险情况"
              @click.stop="openRiskDetail(row)"
            >—</button>
          </template>
        </el-table-column>

        <!-- 动态账户列（按账户名长度自适应宽度，避免表头截断） -->
        <el-table-column
          v-for="acc in accountColumns"
          :key="acc.account_id"
          :label="acc.account_name"
          :prop="`account_weights.${acc.account_id}`"
          :min-width="getAccountColWidth(acc.account_name)"
          align="right"
        >
          <template #header>
            <span class="acc-col-header">{{ acc.account_name }}</span>
          </template>
          <template #default="{ row }">
            <button
              v-if="row.account_weights[acc.account_id] != null"
              type="button"
              class="acc-weight acc-weight--clickable"
              :title="`点击跳转到「${acc.account_name}」持仓分析${row.industry_l1 ? `（筛选 ${row.industry_l1}）` : ''}`"
              @click.stop="goToAccountIndustryHoldings(acc.account_id, row.industry_l1)"
            >
              {{ row.account_weights[acc.account_id].toFixed(1) }}%
            </button>
            <button
              v-else
              type="button"
              class="acc-empty-btn"
              :title="`点击跳转到「${acc.account_name}」持仓分析${row.industry_l1 ? `（筛选 ${row.industry_l1}）` : ''}`"
              @click.stop="goToAccountIndustryHoldings(acc.account_id, row.industry_l1)"
            >—</button>
          </template>
        </el-table-column>

        <!-- 备注（点击行内编辑） -->
        <el-table-column label="备注" prop="note" min-width="100">
          <template #default="{ row }">
            <el-input
              v-if="editingNoteId === row.id"
              v-model="editingNoteValue"
              size="small"
              :disabled="savingNoteIds.has(row.id)"
              @blur="saveNote(row)"
              @keyup.enter="saveNote(row)"
              @keyup.esc="cancelEditNote"
              autofocus
            />
            <span v-else class="note-text" @click="startEditNote(row)" :title="row.note || '点击编辑备注'">
              {{ row.note || '—' }}
            </span>
          </template>
        </el-table-column>

        <!-- 操作（极简文字链接，对齐持仓分析） -->
        <el-table-column label="操作" width="54" align="center">
          <template #default="{ row }">
            <button type="button" class="row-action-btn row-action-btn--danger" @click.stop="doDelete(row)">移除</button>
          </template>
        </el-table-column>
      </el-table>

      <!-- 吸底水平滚动条 -->
      <div v-show="hasHorizontalOverflow" class="sticky-x-scrollbar" role="region" aria-label="自选股水平滚动条">
        <button type="button" class="sticky-x-arrow" :disabled="tableScrollLeft <= 1" aria-label="向左滑动" @click="scrollTableHorizontally(-320)">‹</button>
        <div ref="stickyScrollbarRef" class="sticky-x-track" @scroll="onStickyScroll">
          <div class="sticky-x-spacer" :style="{ width: spacerWidth + 'px' }"></div>
        </div>
        <button type="button" class="sticky-x-arrow" :disabled="tableScrollLeft >= tableMaxScrollLeft - 1" aria-label="向右滑动" @click="scrollTableHorizontally(320)">›</button>
      </div>
    </div>

    <!-- 空状态 -->
    <div v-if="!loading && items.length === 0" class="empty-tip">
      <el-empty description="暂无自选股，请通过右上角搜索框添加或导入">
        <template #image>
          <el-icon :size="48" style="color: var(--text-muted)"><Star /></el-icon>
        </template>
      </el-empty>
    </div>

    <!-- 导入弹窗 -->
    <el-dialog v-model="importDialog" title="导入证券软件自选股" width="min(680px, 95vw)">
      <p>以平安证券为例：选中自选股板块 → 设置 → 数据导出（34）→ 导出所有显示。支持 Excel（.xls、.xlsx）和 TXT、CSV 文件。</p>
      <p v-if="importPreview">新增 {{ importPreview.counts.new }} 只，恢复已移除 {{ importPreview.counts.restore }} 只，已存在 {{ importPreview.counts.existing }} 只，跳过 {{ importPreview.skipped.length }} 行。</p>
      <p>北交所股票自动剔除。本次按清单合并，保留已有股票的加入日期、参考价和备注。添加价取确认导入时的实时行情，行情暂缺时留空。</p>
      <el-table :data="importPreview?.items || []" max-height="300" size="small">
        <el-table-column prop="ts_code" label="代码" width="120" />
        <el-table-column prop="name" label="名称" />
        <el-table-column label="处理" width="130"><template #default="{row}">{{ ({new:'新增',restore:'恢复',existing:'保留原记录'} as Record<string,string>)[row.action] }}</template></el-table-column>
      </el-table>
      <el-table v-if="importPreview?.skipped.length" :data="importPreview.skipped" max-height="160" size="small">
        <el-table-column prop="line" label="行" width="55" />
        <el-table-column prop="value" label="内容" width="140" />
        <el-table-column prop="reason" label="跳过原因" />
      </el-table>
      <template #footer>
        <el-button @click="importDialog=false" :disabled="importing">取消</el-button>
        <el-button type="primary" @click="commitImport" :loading="importing" :disabled="!importPreview">导入清单</el-button>
      </template>
    </el-dialog>

    <!-- 全站统一「个股投研工作台」右侧全高抽屉 -->
    <StockWorkspaceDrawer
      v-model:visible="detailVisible"
      context="watchlist"
      :stock="detailStock"
      :stock-list="sortedItems"
      :resolve-price="currentPrice"
      :account-name="currentAccount?.name || ''"
      :total-assets="accountTotalAssets"
      :cash-balance="accountCashBalance"
      :holdings="accountHoldings"
      :max-industry-pct="strategyMaxIndustryPct"
      :max-stock-pct="strategyMaxStockPct"
      @select-stock="(row) => { detailStock = row }"
      @trade-success="handleDrawerTradeSuccess"
    />

    <!-- 评分计算细则与风险详情抽屉（对齐估值选股页） -->
    <StockRiskScoreDrawer
      v-model:visible="riskDetailVisible"
      :stock="riskDetailStock"
      :price="riskDetailStock ? currentPrice(riskDetailStock) : null"
    />

  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, nextTick, onMounted, onUnmounted, onActivated, onDeactivated } from 'vue'
import { useStickyTableHorizontalScroll } from '../composables/useStickyTableHorizontalScroll'
import { holdingsService, notifyHoldingsChanged, getAccountRevision, strategyRevision, watchlistRevision } from '../services/holdings'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Loading, MagicStick, Star } from '@element-plus/icons-vue'
import { storeToRefs } from 'pinia'
import { watchlistService } from '../services/watchlist'
import { strategyService } from '../services/strategy'
import { useAccountStore } from '../stores/account'
import { useAiDiagnosisStore } from '../stores/aiDiagnosis'
import AiDiagnosisPanel from '../components/AiDiagnosisPanel.vue'
import StockWorkspaceDrawer from '../components/StockWorkspaceDrawer.vue'
import StockRiskScoreDrawer from '../components/StockRiskScoreDrawer.vue'
import type { HoldingBrief } from '../utils/watchlistBuyPlan'
import api from '../api'

defineOptions({ name: 'Watchlist' })

// 顶栏 Teleport 挂载控制
const headerSlotReady = ref(false)
const isRouteActive = ref(true)

const router = useRouter()

// 当前账户持仓 & 策略配置（用于自选股持仓标识与决策弹窗）
const accountStore = useAccountStore()
const { currentAccountId, currentAccount } = storeToRefs(accountStore)
const accountHoldings = ref<HoldingBrief[]>([])
const accountTotalAssets = ref(0)
const accountCashBalance = ref(0)
const strategyMaxIndustryPct = ref(3.0)
const strategyMaxStockPct = ref<number | undefined>(undefined)

const heldCodesSet = computed(
  () => new Set(accountHoldings.value.filter((h) => h.quantity > 0).map((h) => h.ts_code))
)

const detailVisible = ref(false)
const detailStock = ref<any | null>(null)
const riskDetailVisible = ref(false)
const riskDetailStock = ref<any | null>(null)

const aiDiagStore = useAiDiagnosisStore()
const wlAiTask = computed(() => aiDiagStore.getTask('watchlist', currentAccountId.value, wlAiContextKey.value))
const wlAiLoading = computed(() => wlAiTask.value.status === 'running')
const wlAiCurrentRunning = computed(() => wlAiLoading.value && wlAiTask.value.contextKey === wlAiContextKey.value)
const wlAiElapsedSec = computed(() => aiDiagStore.getElapsedSec('watchlist', currentAccountId.value, wlAiContextKey.value))
const wlAiContextStale = computed(
  () => Boolean(wlAiTask.value.contextKey && wlAiTask.value.contextKey !== wlAiContextKey.value),
)
const preparingWlAi = ref(false)

async function runWatchlistAiDiagnosis(force = false) {
  if (preparingWlAi.value) return
  // 同一账户同条件后台运行中且非强制重跑：直接恢复面板
  if (wlAiLoading.value && !force && wlAiTask.value.contextKey === wlAiContextKey.value) {
    await aiDiagStore.triggerOrResume('watchlist', {
      contextKey: wlAiContextKey.value,
      accountId: currentAccountId.value || '',
      contextLabel: wlAiTask.value.contextLabel,
      force: false,
      runner: async () => wlAiTask.value.result || {},
    })
    return
  }
  const targetAccId = currentAccountId.value || ''
  const needListSync = listStatus.value !== 'ready' || lastWatchlistRev !== watchlistRevision.value
  const needHoldingsSync = Boolean(
    targetAccId &&
      (holdingsStatus.value !== 'ready' ||
        holdingsLoadedAccountId.value !== targetAccId ||
        holdingsLoadedRev.value !== getAccountRevision(targetAccId)),
  )
  if (needListSync || needHoldingsSync) {
    preparingWlAi.value = true
    try {
      const jobs: Promise<any>[] = []
      if (needListSync) jobs.push(loadData())
      if (needHoldingsSync) jobs.push(loadAccountHoldings(holdingsLoadedRev.value !== getAccountRevision(targetAccId)))
      await Promise.all(jobs)
    } finally {
      preparingWlAi.value = false
    }
    if (listStatus.value !== 'ready' || lastWatchlistRev !== watchlistRevision.value) {
      ElMessage.warning('自选股列表尚未同步完成，请稍后重试')
      return
    }
    if (
      targetAccId &&
      (targetAccId !== (currentAccountId.value || '') ||
        holdingsStatus.value !== 'ready' ||
        holdingsLoadedAccountId.value !== targetAccId ||
        holdingsLoadedRev.value !== getAccountRevision(targetAccId))
    ) {
      ElMessage.warning('当前账户持仓尚未就绪，暂无法生成准确的 AI 诊断（避免误判持仓状态），请稍后重试')
      return
    }
  }
  const totalCount = sortedItems.value.length
  if (totalCount === 0) {
    ElMessage.warning('当前列表为空，请先添加或放宽筛选条件')
    return
  }
  const accId = currentAccountId.value || null
  const accName = currentAccount.value?.name || accId || '未选账户'
  const filterParts: string[] = []
  if (quickFilter.value && quickFilter.value !== 'all') filterParts.push(`快捷筛选=${quickFilter.value}`)
  if (industryFilter.value) filterParts.push(`行业=${industryFilter.value}`)
  if (tableFilter.value.trim()) filterParts.push(`关键词=${tableFilter.value.trim()}`)
  const filterSummary = filterParts.length > 0 ? filterParts.join(' · ') : '全部自选'
  const sortSummary = sortState.value?.prop ? `${sortState.value.prop} (${sortState.value.order || 'default'})` : '当前表格顺序'
  const payloadItems = sortedItems.value.slice(0, 45).map((r: any) => ({
    ts_code: r.ts_code,
    name: r.name,
    industry_l1: r.industry_l1 || r.tdx_l1 || r.industry,
    price: currentPrice(r),
    pb: r.pb,
    pe_ttm: r.pe_ttm ?? r.pe,
    roe_ttm: r.roe_ttm,
    score: r.score,
    risk_level: r.risk_level,
    change_from_added_pct: addedChangePct(r),
    is_held: heldCodesSet.value.has(r.ts_code),
    note: r.note,
  }))
  await aiDiagStore.triggerOrResume('watchlist', {
    contextKey: wlAiContextKey.value,
    accountId: accId || '',
    contextLabel: `${accName} · ${filterSummary}`,
    force,
    runner: async () => {
      const res = await strategyService.diagnoseWatchlistAi({
        account_id: accId,
        filter_summary: filterSummary,
        total_count: totalCount,
        sort_summary: sortSummary,
        items: payloadItems,
      })
      return res.data
    },
  })
}

const wlTableRef = ref<any>(null)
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
} = useStickyTableHorizontalScroll(wlTableRef, stickyScrollbarRef)

function openStockDetail(row: any) {
  detailStock.value = row
  detailVisible.value = true
}

function openRiskDetail(row: any) {
  riskDetailStock.value = row
  riskDetailVisible.value = true
}

function goToAccountIndustryHoldings(accountId: string, industryL1?: string) {
  if (accountId && accountId !== currentAccountId.value) {
    accountStore.switchAccount(accountId)
  }
  router.push({
    path: '/holdings',
    query: industryL1 ? { l1_industry: industryL1 } : {},
  })
}

function handleRowClick(row: any, column: any) {
  if (!row || !column) return
  if (
    column.property === 'ts_code' ||
    column.property === 'industry_l1' ||
    column.property === 'note' ||
    String(column.property || '').startsWith('account_weights.') ||
    column.label === '股票' ||
    column.label === '行业' ||
    column.label === '备注' ||
    column.label === '操作'
  ) {
    return
  }
  openRiskDetail(row)
}

let holdingsReqId = 0
let holdingsReqAccId = ''
let holdingsReqRev = -1
const holdingsLoading = ref(false)
const holdingsStatus = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
const holdingsLoadedAccountId = ref('')
const holdingsLoadedRev = ref(-1)

async function loadAccountHoldings(force = false) {
  const accId = currentAccountId.value
  const reqId = ++holdingsReqId
  if (!accId) {
    holdingsReqAccId = ''
    holdingsReqRev = -1
    holdingsLoading.value = false
    holdingsStatus.value = 'ready'
    holdingsLoadedAccountId.value = ''
    holdingsLoadedRev.value = getAccountRevision('')
    accountHoldings.value = []
    accountTotalAssets.value = 0
    accountCashBalance.value = 0
    lastHoldingsAccountId = ''
    lastHoldingsRev = getAccountRevision('')
    return
  }
  const reqRev = getAccountRevision(accId)
  holdingsReqAccId = accId
  holdingsReqRev = reqRev
  holdingsLoading.value = true
  holdingsStatus.value = 'loading'
  try {
    const res = await holdingsService.analyzeHoldings(accId, { force })
    if (reqId !== holdingsReqId || accId !== currentAccountId.value) return
    if (getAccountRevision(accId) !== reqRev) {
      if (isRouteActive.value) {
        await loadAccountHoldings(true)
      } else {
        holdingsStatus.value = 'idle'
      }
      return
    }
    if (res.data?.status === 'success') {
      const reserveCash = Math.max(0, Number(res.data.reserve_cash ?? currentAccount.value?.reserve_cash ?? 0))
      const cashBalance = Number(res.data.cash_balance ?? currentAccount.value?.cash_balance ?? 0)
      const totalAssets = Number(res.data.effective_total_assets ?? ((res.data.total_assets ?? 0) + reserveCash))
      accountTotalAssets.value = totalAssets
      accountCashBalance.value = cashBalance + reserveCash
      const list = Array.isArray(res.data.holdings) ? res.data.holdings : []
      accountHoldings.value = list
        .filter((h: any) => Number(h.quantity || 0) > 0)
        .map((h: any) => {
          const mv = Number(h.market_value || 0)
          return {
            ts_code: h.ts_code,
            name: h.name,
            quantity: Number(h.quantity || 0),
            market_value: mv,
            actual_weight: h.actual_weight != null ? Number(h.actual_weight) : (totalAssets > 0 ? mv / totalAssets : 0),
            cost: h.cost != null ? Number(h.cost) : undefined,
            total_cost: h.total_cost != null ? Number(h.total_cost) : undefined,
            profit: h.profit != null ? Number(h.profit) : undefined,
            profit_pct: h.profit_pct != null ? Number(h.profit_pct) : undefined,
            industry_l1: h.industry_l1 || h.tdx_l1 || undefined,
            industry: h.industry || undefined,
          }
        })
      holdingsStatus.value = 'ready'
      holdingsLoadedAccountId.value = accId
      holdingsLoadedRev.value = reqRev
      lastHoldingsAccountId = accId
      lastHoldingsRev = reqRev
    } else if (res.data?.status === 'warning') {
      // 纯现金空持仓账户（接口返回 warning + 空 holdings）属于已确认空仓，而非加载失败
      accountHoldings.value = []
      holdingsStatus.value = 'ready'
      holdingsLoadedAccountId.value = accId
      holdingsLoadedRev.value = reqRev
      lastHoldingsAccountId = accId
      lastHoldingsRev = reqRev
    } else {
      holdingsStatus.value = 'error'
    }
  } catch {
    if (reqId !== holdingsReqId || accId !== currentAccountId.value) return
    holdingsStatus.value = 'error'
  } finally {
    if (reqId === holdingsReqId) holdingsLoading.value = false
  }
}

async function loadStrategyLimits() {
  try {
    const res = await strategyService.getConfig('dashu_v1')
    const pl = res.data?.data?.config?.buy_rules?.position_limits
    if (pl?.max_industry_pct != null && Number.isFinite(Number(pl.max_industry_pct))) {
      strategyMaxIndustryPct.value = Number(pl.max_industry_pct)
    }
    if (pl?.max_stock_pct != null && Number.isFinite(Number(pl.max_stock_pct))) {
      strategyMaxStockPct.value = Number(pl.max_stock_pct)
    } else {
      strategyMaxStockPct.value = undefined
    }
  } catch {
    // 使用默认值 3.0%
  }
}

let lastHoldingsAccountId = ''
let lastHoldingsRev = -1
let lastStrategyRev = -1
let strategyLimitsLoaded = false

function handleDrawerTradeSuccess(affectedAccountId?: unknown) {
  const cur = currentAccountId.value
  const affected = (typeof affectedAccountId === 'string' && affectedAccountId) || cur
  notifyHoldingsChanged(affected)
  if (affected === cur) loadAccountHoldings(true)
}

watch(currentAccountId, () => {
  holdingsReqId++
  holdingsReqAccId = ''
  holdingsReqRev = -1
  holdingsLoading.value = false
  holdingsStatus.value = 'idle'
  holdingsLoadedAccountId.value = ''
  holdingsLoadedRev.value = -1
  accountHoldings.value = []
  accountTotalAssets.value = 0
  accountCashBalance.value = 0
  if (!isRouteActive.value) return
  loadAccountHoldings()
})

const importInput = ref<HTMLInputElement | null>(null)
const filterInputRef = ref<HTMLInputElement | null>(null)

function openImportPicker() {
  if (!importInput.value) return
  importInput.value.value = ''
  importInput.value.click()
}
const importDialog = ref(false)
const importing = ref(false)
const importPreview = ref<any>(null)
let importFile: File | null = null

async function previewImport(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  importing.value = true
  importPreview.value = null
  importFile = null
  try {
    const response = await watchlistService.importFile(file)
    importPreview.value = response.data
    importFile = file
    importDialog.value = true
  } catch (error: any) {
    ElMessage.error(error.response?.data?.detail || '读取清单失败')
  } finally { importing.value = false }
}

async function commitImport() {
  if (!importFile || importing.value) return
  importing.value = true
  try {
    const response = await watchlistService.importFile(importFile, false)
    ElMessage.success(response.data.message)
    if (response.data.no_price) ElMessage.warning(`${response.data.no_price} 只股票暂缺加入参考价，已留空`)
    importDialog.value = false
    importFile = null
    await loadData()
  } catch (error: any) {
    ElMessage.error(error.response?.data?.detail || '导入失败')
  } finally { importing.value = false }
}

// ── State ──
const loading = ref(false)
const items = ref<any[]>([])
const removedCount = ref(0)
const accountColumns = ref<{ account_id: string; account_name: string }[]>([])
const priceMap = ref<Map<string, number>>(new Map())
const quoteChangePctMap = ref<Map<string, number>>(new Map())
const isATrading = ref(false)
const sortState = ref<{ prop: string; order: string } | null>(null)
const searchQuery = ref('')
const tableFilter = ref('')
const industryFilter = ref('')
type QuickFilterKey = 'all' | 'high_score' | 'below_added' | 'above_added'
const quickFilter = ref<QuickFilterKey>('all')

const wlAiContextKey = computed(() =>
  JSON.stringify({
    acc: currentAccountId.value || '',
    accRev: getAccountRevision(currentAccountId.value || ''),
    wlRev: watchlistRevision.value,
    stratRev: strategyRevision.value,
    qf: quickFilter.value,
    ind: industryFilter.value,
    tf: tableFilter.value.trim(),
    sort: sortState.value,
    n: sortedItems.value.length,
    sample: sortedItems.value.slice(0, 45).map((r: any) => [
      r.ts_code,
      currentPrice(r),
      addedChangePct(r) != null ? Number(addedChangePct(r)!.toFixed(2)) : null,
      r.score ?? null,
      r.pb ?? null,
      r.pe_ttm ?? r.pe ?? null,
      r.roe_ttm ?? null,
      r.risk_level || '',
      r.note || '',
      heldCodesSet.value.has(r.ts_code) ? 1 : 0,
    ]),
  }),
)
const QUICK_FILTER_OPTIONS: Array<{ key: QuickFilterKey; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'high_score', label: '高分 ≥80' },
  { key: 'below_added', label: '低于添加价' },
  { key: 'above_added', label: '高于添加价' },
]

const editingNoteId = ref<number | null>(null)
const editingNoteValue = ref('')
const savingNoteIds = ref<Set<number>>(new Set())
let noteEditSession = 0
let activeNoteSession = 0
let pollTimer: ReturnType<typeof setInterval> | null = null

// ── Helpers ──
function currentPrice(row: any): number | null {
  return priceMap.value.get(row.ts_code) ?? row.latest ?? null
}

function realtimeChangePct(row: any): number | null {
  const chg = quoteChangePctMap.value.get(row.ts_code)
  return chg != null && Number.isFinite(chg) ? chg : null
}

function addedChangePct(row: any): number | null {
  const price = currentPrice(row)
  if (price == null || !row.added_price || row.added_price <= 0) return null
  return (price - row.added_price) / row.added_price * 100
}

function formatScore(val: number | null | undefined): string {
  if (val == null || !Number.isFinite(val)) return '—'
  return Number.isInteger(val) ? String(val) : val.toFixed(1)
}

function riskRank(level?: string | null): number | null {
  if (level === 'high') return 3
  if (level === 'medium') return 2
  if (level === 'low') return 1
  return null
}

function riskTooltip(row: any): string {
  const parts: string[] = []
  if (row.debt_ratio_pct != null) parts.push(`负债率 ${Number(row.debt_ratio_pct).toFixed(1)}%${row.ok_debt === 0 ? '(偏高)' : ''}`)
  if (row.goodwill_intangibles_pct != null) parts.push(`商誉 ${Number(row.goodwill_intangibles_pct).toFixed(1)}%${row.ok_goodwill === 0 ? '(偏高)' : ''}`)
  if (row.controller_pledge_pct != null) parts.push(`质押率 ${Number(row.controller_pledge_pct).toFixed(1)}%${row.ok_pledge === 0 ? '(偏高)' : ''}`)
  if (row.is_st) parts.push('ST/退市风险')
  if (row.has_major_event) parts.push('重大负面事项')
  if (row.risk_updated_at) parts.push(`更新 ${String(row.risk_updated_at).slice(0, 10)}`)
  return parts.length ? parts.join(' · ') : '已扫描财务风险'
}

function scoreClass(score: number): string {
  if (score >= 80) return 'score-high'
  if (score >= 60) return 'score-mid'
  return 'score-low'
}

function getRowClass({ row }: { row: any }): string {
  if (row?.score != null && row.score >= 80) return 'row-score-high'
  if (row?.score != null && row.score >= 60) return 'row-score-mid'
  return ''
}

function toggleIndustryFilter(ind?: string) {
  if (!ind) return
  industryFilter.value = industryFilter.value === ind ? '' : ind
}

const quickFilterCounts = computed<Record<QuickFilterKey, number>>(() => {
  const list = items.value
  return {
    all: list.length,
    high_score: list.filter((r) => r.score != null && r.score >= 80).length,
    below_added: list.filter((r) => {
      const chg = addedChangePct(r)
      return chg != null && chg < 0
    }).length,
    above_added: list.filter((r) => {
      const chg = addedChangePct(r)
      return chg != null && chg > 0
    }).length,
  }
})

const hasActiveFilter = computed(() =>
  Boolean(tableFilter.value.trim() || industryFilter.value || quickFilter.value !== 'all')
)

function resetFilters() {
  tableFilter.value = ''
  industryFilter.value = ''
  quickFilter.value = 'all'
}

// ── Computed Filter & Sort ──
const filteredItems = computed(() => {
  let list = items.value
  if (quickFilter.value === 'high_score') {
    list = list.filter((r) => r.score != null && r.score >= 80)
  } else if (quickFilter.value === 'below_added') {
    list = list.filter((r) => {
      const chg = addedChangePct(r)
      return chg != null && chg < 0
    })
  } else if (quickFilter.value === 'above_added') {
    list = list.filter((r) => {
      const chg = addedChangePct(r)
      return chg != null && chg > 0
    })
  }

  if (industryFilter.value) {
    list = list.filter((r) => r.industry_l1 === industryFilter.value)
  }

  const kw = tableFilter.value.trim().toLowerCase()
  if (kw) {
    list = list.filter(
      (r) =>
        String(r.ts_code || '').toLowerCase().includes(kw) ||
        String(r.name || '').toLowerCase().includes(kw) ||
        String(r.industry_l1 || '').toLowerCase().includes(kw) ||
        String(r.industry || '').toLowerCase().includes(kw) ||
        String(r.note || '').toLowerCase().includes(kw)
    )
  }
  return list
})

const sortedItems = computed(() => {
  const base = filteredItems.value
  if (!sortState.value) return base
  const { prop, order } = sortState.value
  const dir = order === 'ascending' ? 1 : -1
  return [...base].sort((a, b) => {
    let va: any, vb: any
    if (prop === 'change_pct') {
      va = realtimeChangePct(a)
      vb = realtimeChangePct(b)
    } else if (prop === 'risk_level') {
      va = riskRank(a.risk_level)
      vb = riskRank(b.risk_level)
    } else {
      va = a[prop]
      vb = b[prop]
    }
    const aNul = va == null
    const bNul = vb == null
    if (aNul && bNul) return 0
    if (aNul) return 1
    if (bNul) return -1
    if (va < vb) return -dir
    if (va > vb) return dir
    return 0
  })
})

function handleSortChange({ prop, order }: { prop: string; order: string | null }) {
  sortState.value = order ? { prop, order } : null
}

watch([() => sortedItems.value.length, () => accountColumns.value.length], () => {
  nextTick(() => syncTableScroll())
})

// ── Data Loading ──
let listReqId = 0
let listReqRev = -1
let quoteReqId = 0
let lastWatchlistRev = -1
const listStatus = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')

async function loadData() {
  const reqId = ++listReqId
  const reqRev = watchlistRevision.value
  listReqRev = reqRev
  loading.value = true
  listStatus.value = 'loading'
  try {
    const res = await watchlistService.getItems()
    if (reqId !== listReqId) return
    if (watchlistRevision.value !== reqRev) {
      if (isRouteActive.value) {
        await loadData()
      } else {
        listStatus.value = 'idle'
      }
      return
    }
    accountColumns.value = res.data?.accounts || []
    items.value = res.data?.data || []
    removedCount.value = res.data?.removed_count ?? 0
    lastWatchlistRev = reqRev
    listStatus.value = 'ready'
    if (items.value.length > 0) {
      fetchQuotes()
    } else {
      quoteReqId++
      priceMap.value = new Map()
      quoteChangePctMap.value = new Map()
    }
  } catch {
    if (reqId !== listReqId) return
    listStatus.value = 'error'
    ElMessage.error('加载自选股失败')
  } finally {
    if (reqId === listReqId) loading.value = false
  }
}

function getAccountColWidth(name: string): number {
  const len = (name || '').length
  return Math.max(56, len * 8 + 20)
}

// ── Real-time Quotes ──
async function fetchQuotes() {
  if (items.value.length === 0) return
  const reqId = ++quoteReqId
  const codes = items.value.map((i) => i.ts_code)
  try {
    const res = await api.get('/api/quotes/realtime', { params: { codes: codes.join(',') } })
    if (reqId !== quoteReqId) return
    isATrading.value = Boolean(res.data?.is_a_trading)
    const qdata = res.data?.data || {}
    const newMap = new Map<string, number>()
    const newChgMap = new Map<string, number>()
    for (const [code, q] of Object.entries(qdata)) {
      const qObj = q as any
      const p = qObj.price ?? qObj.close
      if (p != null && Number(p) > 0) newMap.set(code, parseFloat(p))
      const chg = qObj.change_pct
      if (chg != null && Number.isFinite(Number(chg))) {
        newChgMap.set(code, Number(chg))
      } else if (p != null && qObj.prev_close != null && Number(qObj.prev_close) > 0) {
        newChgMap.set(code, ((Number(p) - Number(qObj.prev_close)) / Number(qObj.prev_close)) * 100)
      }
    }
    priceMap.value = newMap
    quoteChangePctMap.value = newChgMap
  } catch {
    // 静默
  }
}

function startPolling() {
  stopPolling()
  pollTimer = setInterval(() => {
    if (document.hidden) return
    fetchQuotes()
  }, 30000)
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer)
    pollTimer = null
  }
}

// ── Stock Search ──
let searchDebounce: ReturnType<typeof setTimeout> | null = null

function fetchSuggestions(query: string, cb: (results: any[]) => void) {
  if (!query || query.length < 1) { cb([]); return }
  if (searchDebounce) clearTimeout(searchDebounce)
  searchDebounce = setTimeout(async () => {
    try {
      const res = await api.get('/api/market/search', { params: { q: query } })
      const raw: any[] = res.data?.results || res.data?.data || res.data || []
      const filtered = raw.filter((s: any) => {
        const code: string = (s.ts_code || s.value || '').toUpperCase()
        return code.endsWith('.SH') || code.endsWith('.SZ')
      })
      cb(filtered.map((s: any) => ({
        ts_code: s.ts_code || s.value,
        name:    s.name || s.label,
        industry: s.industry || '',
        value:   s.ts_code || s.value,
        label:   `${s.ts_code || s.value} ${s.name || s.label}`,
      })))
    } catch {
      cb([])
    }
  }, 300)
}

async function handleSelect(item: any) {
  searchQuery.value = ''
  try {
    await watchlistService.addItem(item.ts_code, item.name)
    ElMessage.success(`已添加 ${item.name}`)
    await loadData()
  } catch (err: any) {
    const msg = err?.response?.data?.detail || '添加失败'
    ElMessage.error(msg)
  }
}

// ── Note Edit ──
function startEditNote(row: any) {
  if (row?.id == null || savingNoteIds.value.has(row.id)) return
  activeNoteSession = ++noteEditSession
  editingNoteId.value = row.id
  editingNoteValue.value = row.note || ''
}

function cancelEditNote() {
  activeNoteSession = ++noteEditSession
  editingNoteId.value = null
}

async function saveNote(row: any) {
  const rowId = row?.id
  if (rowId == null || editingNoteId.value !== rowId || savingNoteIds.value.has(rowId)) return
  const sessionId = activeNoteSession
  const noteToSave = editingNoteValue.value
  const revBefore = watchlistRevision.value
  const nextSaving = new Set(savingNoteIds.value)
  nextSaving.add(rowId)
  savingNoteIds.value = nextSaving
  try {
    await watchlistService.updateItem(rowId, { note: noteToSave })
    listReqId++
    loading.value = false
    const liveRow = items.value.find((item) => item.id === rowId)
    if (liveRow) liveRow.note = noteToSave
    row.note = noteToSave
    if (listStatus.value === 'ready' && lastWatchlistRev === revBefore) {
      lastWatchlistRev = watchlistRevision.value
    }
  } catch {
    ElMessage.error('保存备注失败')
  } finally {
    const rest = new Set(savingNoteIds.value)
    rest.delete(rowId)
    savingNoteIds.value = rest
    if (editingNoteId.value === rowId && activeNoteSession === sessionId) {
      editingNoteId.value = null
    }
  }
}

// ── Delete ──
async function doDelete(row: any) {
  try {
    await ElMessageBox.confirm(`确认从自选列表移除 ${row.name}？`, '移除确认', {
      confirmButtonText: '移除',
      cancelButtonText: '取消',
      type: 'warning',
    })
    const revBefore = watchlistRevision.value
    await watchlistService.deleteItem(row.id)
    listReqId++
    loading.value = false
    items.value = items.value.filter((i) => i.id !== row.id)
    if (editingNoteId.value === row.id) {
      cancelEditNote()
    }
    removedCount.value += 1
    if (listStatus.value === 'ready' && lastWatchlistRev === revBefore) {
      lastWatchlistRev = watchlistRevision.value
    }
    ElMessage.success('已移除')
  } catch (e: any) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error('移除失败')
  }
}

// ── Clear Removed ──
async function doClearRemoved() {
  try {
    await ElMessageBox.confirm('确认物理删除所有已移除记录？此操作不可恢复。', '清理确认', {
      confirmButtonText: '清理',
      cancelButtonText: '取消',
      type: 'warning',
    })
    const revBefore = watchlistRevision.value
    const res = await watchlistService.clearRemoved()
    listReqId++
    loading.value = false
    removedCount.value = 0
    if (listStatus.value === 'ready' && lastWatchlistRev === revBefore) {
      lastWatchlistRev = watchlistRevision.value
    }
    ElMessage.success(res.data?.message || '清理完成')
  } catch (e: any) {
    if (e !== 'cancel' && e !== 'close') ElMessage.error('清理失败')
  }
}

// 全局 `/` 快捷键聚焦筛选框
function handleGlobalKeydown(e: KeyboardEvent) {
  if (!isRouteActive.value || e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return
  const tag = (e.target as HTMLElement | null)?.tagName
  if (tag === 'INPUT' || tag === 'TEXTAREA' || (e.target as HTMLElement | null)?.isContentEditable) return
  e.preventDefault()
  filterInputRef.value?.focus()
}

// ── Lifecycle ──
onMounted(() => {
  headerSlotReady.value = !!document.getElementById('header-right-slot')
  window.addEventListener('keydown', handleGlobalKeydown)
  lastStrategyRev = strategyRevision.value
  strategyLimitsLoaded = true
  loadData()
  loadAccountHoldings()
  loadStrategyLimits()
  startPolling()
})
onActivated(() => {
  isRouteActive.value = true
  headerSlotReady.value = !!document.getElementById('header-right-slot')
  const curWlRev = watchlistRevision.value
  if (
    !(listStatus.value === 'loading' && listReqRev === curWlRev) &&
    (listStatus.value !== 'ready' || curWlRev !== lastWatchlistRev)
  ) {
    loadData()
  }
  const accId = currentAccountId.value || ''
  const curHoldingsRev = getAccountRevision(accId)
  if (
    !(holdingsLoading.value && holdingsReqAccId === accId && holdingsReqRev === curHoldingsRev) &&
    (accId !== lastHoldingsAccountId ||
      curHoldingsRev !== lastHoldingsRev ||
      holdingsStatus.value !== 'ready' ||
      holdingsLoadedAccountId.value !== accId ||
      holdingsLoadedRev.value !== curHoldingsRev)
  ) {
    loadAccountHoldings(curHoldingsRev !== lastHoldingsRev && accId === lastHoldingsAccountId)
  }
  if (!strategyLimitsLoaded || strategyRevision.value !== lastStrategyRev) {
    strategyLimitsLoaded = true
    lastStrategyRev = strategyRevision.value
    loadStrategyLimits()
  }
  startPolling()
})
onDeactivated(() => {
  isRouteActive.value = false
  stopPolling()
})
onUnmounted(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
  stopPolling()
})
</script>

<style scoped>
.watchlist-page { padding: 0; }

/* ══════════════════════════════════════════
   TOP-BAR STATS — Teleport 注入 #header-right-slot
   ══════════════════════════════════════════ */
.wl-top-stats { display: flex; align-items: center; gap: 0; }
.wl-top-stat {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  padding: 0 14px;
}
.wl-top-divider {
  width: 1px;
  height: 26px;
  background: rgba(255, 255, 255, 0.10);
  flex-shrink: 0;
}
[data-theme="light"] .wl-top-divider { background: rgba(0, 0, 0, 0.10); }
.wl-top-label {
  font-size: 10px;
  color: var(--text-muted);
  letter-spacing: 0.05em;
  line-height: 1.1;
  margin-bottom: 2px;
  white-space: nowrap;
}
.wl-top-value {
  font-size: 14.5px;
  font-weight: 700;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  color: var(--text-color);
  line-height: 1.2;
  white-space: nowrap;
}
.wl-top-unit { font-size: 11px; font-weight: 500; color: var(--text-muted); }
.wl-val-good { color: var(--success-color); }
.wl-val-dn   { color: var(--primary-color); }

/* ══════════════════════════════════════════
   TOPBAR — 单行顶部操作带（对齐持仓分析）
   ══════════════════════════════════════════ */
.wl-topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.wl-topbar-left {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex-wrap: wrap;
}
.wl-topbar-right {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex-wrap: nowrap;
  margin-left: auto;
}
.wl-topbar-divider {
  width: 1px;
  height: 22px;
  background: var(--border-color);
  flex-shrink: 0;
}

/* 快捷胶囊 */
.quick-filter {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.08);
}
[data-theme="light"] .quick-filter {
  background: rgba(0, 0, 0, 0.04);
  border-color: rgba(0, 0, 0, 0.08);
}
.qf-btn {
  padding: 4px 9px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 500;
  font-family: inherit;
  line-height: 1.4;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, color 0.15s ease;
}
.qf-btn:hover { color: var(--text-color); }
.qf-btn.is-active {
  background: rgba(37, 99, 235, 0.16);
  color: var(--primary-color);
  font-weight: 600;
}
.qf-count {
  margin-left: 3px;
  font-size: 10.5px;
  font-weight: 600;
  opacity: 0.65;
  font-variant-numeric: tabular-nums;
}

/* 表内过滤框 */
.search-wrap { position: relative; display: flex; align-items: center; }
.search-icon {
  position: absolute;
  left: 10px;
  width: 14px;
  height: 14px;
  color: var(--text-muted);
  pointer-events: none;
}
.filter-input {
  padding: 5px 26px 5px 30px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid rgba(255, 255, 255, 0.08);
  color: var(--text-color);
  font-size: 12.5px;
  font-family: inherit;
  width: 180px;
  outline: none;
  transition: border-color 0.15s, background 0.15s;
}
[data-theme="light"] .filter-input {
  background: rgba(0, 0, 0, 0.03);
  border-color: rgba(0, 0, 0, 0.10);
}
.filter-input::placeholder { color: var(--text-muted); }
.filter-input:focus {
  border-color: rgba(37, 99, 235, 0.45);
  background: rgba(37, 99, 235, 0.05);
}
.search-kbd {
  position: absolute;
  right: 7px;
  top: 50%;
  transform: translateY(-50%);
  padding: 1px 5px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, 0.10);
  background: rgba(255, 255, 255, 0.06);
  color: var(--text-muted);
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 10.5px;
  line-height: 14px;
  opacity: 0.7;
  pointer-events: none;
}
[data-theme="light"] .search-kbd {
  border-color: rgba(0, 0, 0, 0.12);
  background: rgba(0, 0, 0, 0.04);
}
.search-clear {
  position: absolute;
  right: 6px;
  border: none;
  background: transparent;
  color: var(--text-muted);
  font-size: 14px;
  cursor: pointer;
  line-height: 1;
  padding: 0 3px;
}
.search-clear:hover { color: var(--text-color); }

.ind-filter-chip {
  padding: 3px 9px;
  border-radius: 6px;
  border: 1px solid rgba(217, 119, 6, 0.35);
  background: rgba(217, 119, 6, 0.10);
  color: var(--warning-color);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}
.result-count {
  font-size: 12px;
  color: var(--text-muted);
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-variant-numeric: tabular-nums;
}
.reset-link {
  border: none;
  background: transparent;
  color: var(--primary-color);
  font-size: 12px;
  cursor: pointer;
  padding: 0;
}
.reset-link:hover { text-decoration: underline; }

.basis-info-btn {
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid var(--border-color);
  color: var(--text-muted);
  font-size: 11.5px;
  cursor: help;
  white-space: nowrap;
}

/* 行情状态徽标 */
.live-badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 10px;
  border-radius: 20px;
  background: rgba(128, 128, 128, 0.10);
  font-size: 11.5px;
  color: var(--text-muted);
  white-space: nowrap;
}
.live-badge.active { background: rgba(48, 209, 88, 0.10); color: var(--success-color); }
.live-dot { width: 5px; height: 5px; border-radius: 50%; background: currentColor; flex-shrink: 0; }
.live-badge.active .live-dot { animation: pulse-dot 1.5s ease-in-out infinite; }
@keyframes pulse-dot {
  0%, 100% { opacity: 1; box-shadow: 0 0 0 0 rgba(48, 209, 88, 0.5); }
  50% { opacity: 0.7; box-shadow: 0 0 0 4px rgba(48, 209, 88, 0); }
}

.add-search-input { width: 164px; }
.search-item { display: flex; align-items: center; gap: 8px; font-size: 13px; }
.search-code { font-variant-numeric: tabular-nums; color: var(--text-color); min-width: 86px; }
.search-name { color: var(--text-secondary); }
.search-ind  { color: var(--text-muted); font-size: 11px; }

/* 操作按钮组 */
.action-bar { display: flex; align-items: center; gap: 8px; }
.action-btn {
  padding: 5px 12px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.10);
  color: var(--text-color);
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  font-family: inherit;
  transition: all 0.15s ease;
  white-space: nowrap;
}
[data-theme="light"] .action-btn {
  background: rgba(0, 0, 0, 0.04);
  border-color: rgba(0, 0, 0, 0.10);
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
.action-btn--danger {
  background: rgba(255, 69, 58, 0.10);
  border-color: rgba(255, 69, 58, 0.24);
  color: var(--danger-color);
}
.action-btn--danger:hover:not(:disabled) {
  background: rgba(255, 69, 58, 0.18);
  border-color: rgba(255, 69, 58, 0.38);
}

.loading-area {
  padding: 20px;
  border-radius: 14px;
  background: var(--card-bg);
  border: var(--glass-border);
}

/* ══════════════════════════════════════════
   TABLE SHELL — 玻璃拟态卡片 + 吸顶表头 + 固定左列
   ══════════════════════════════════════════ */
.wl-table-shell {
  position: relative;
  background: var(--card-bg);
  border: var(--glass-border);
  border-radius: 14px;
  box-shadow: var(--glass-shadow);
}
.wl-table { overflow: visible !important; }
.wl-table :deep(.el-table__inner-wrapper) { overflow: visible !important; }

.wl-table :deep(.el-table__header-wrapper) {
  position: sticky;
  top: calc(-1 * var(--layout-main-pad-top, 24px));
  z-index: 20;
  overflow: hidden;
  background: var(--card-bg);
  border-radius: 14px 14px 0 0;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.22);
}
[data-theme="light"] .wl-table :deep(.el-table__header-wrapper) {
  background: var(--card-bg);
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.06);
}
.wl-table :deep(.el-table__header th.el-table__cell) {
  padding: 9px 0 !important;
  border-right: 1px solid var(--border-color) !important;
  text-align: center !important;
}
.wl-table :deep(.el-table__header th.el-table__cell .cell) {
  white-space: nowrap;
  padding-left: 8px !important;
  padding-right: 8px !important;
  text-overflow: clip;
  text-align: center !important;
  justify-content: center;
}

.wl-table :deep(.el-table__body td.el-table__cell) {
  padding: 7px 0 !important;
  border-bottom-color: rgba(255, 255, 255, 0.04) !important;
}
[data-theme="light"] .wl-table :deep(.el-table__body td.el-table__cell) {
  border-bottom-color: rgba(15, 23, 42, 0.06) !important;
}
.wl-table :deep(.el-table__body td.el-table__cell .cell) {
  line-height: 19px;
  padding-left: 8px !important;
  padding-right: 8px !important;
}
.wl-table :deep(.el-table__body tr:last-child td.el-table__cell) { border-bottom: none !important; }
.wl-table :deep(.el-table__body tr:hover td.el-table__cell) { background: rgba(255, 255, 255, 0.035) !important; }
[data-theme="light"] .wl-table :deep(.el-table__body tr:hover td.el-table__cell) { background: rgba(15, 23, 42, 0.028) !important; }

/* 首格 2.5px 强调条 */
.wl-table :deep(tr.row-score-high td.el-table__cell:first-child) {
  box-shadow: inset 2.5px 0 0 var(--success-color) !important;
}
.wl-table :deep(tr.row-score-mid td.el-table__cell:first-child) {
  box-shadow: inset 2.5px 0 0 var(--primary-color) !important;
}

/* 固定左列实底 */
.wl-table :deep(th.el-table-fixed-column--left) { background: var(--card-bg) !important; z-index: 3 !important; }
.wl-table :deep(td.el-table-fixed-column--left) { background: #131823; z-index: 2; }
.wl-table :deep(.el-table__body tr:hover td.el-table-fixed-column--left) { background: #1b202a !important; }
[data-theme="light"] .wl-table :deep(th.el-table-fixed-column--left) { background: var(--card-bg) !important; }
[data-theme="light"] .wl-table :deep(td.el-table-fixed-column--left) { background: #ffffff; }
[data-theme="light"] .wl-table :deep(.el-table__body tr:hover td.el-table-fixed-column--left) { background: #f8fafc !important; }
.wl-table :deep(td.el-table-fixed-column--left)::after,
.wl-table :deep(th.el-table-fixed-column--left)::after {
  content: '';
  position: absolute;
  top: 0; bottom: 0; right: -8px; width: 8px;
  background: linear-gradient(to right, rgba(0, 0, 0, 0.22), rgba(0, 0, 0, 0));
  pointer-events: none;
}

/* ── 单元格排版 ── */
.cell-stock { display: flex; flex-direction: column; align-items: flex-start; text-align: left; gap: 1px; }
.cell-stock--clickable { cursor: pointer; }
.cell-stock--clickable:hover .stk-name { color: var(--primary-color); }
.stk-name-row { display: flex; align-items: center; justify-content: flex-start; gap: 4px; flex-wrap: nowrap; }
.stk-name { font-size: 13px; font-weight: 600; color: var(--text-color); white-space: nowrap; transition: color 0.15s ease; }
.stk-code { font-size: 11px; color: var(--text-muted); font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace; }
.status-badge {
  font-size: 9px;
  line-height: 1.2;
  padding: 1px 4px;
  border-radius: 3px;
  font-weight: 600;
  flex-shrink: 0;
}
.badge-held { color: var(--primary-color); background: rgba(37, 99, 235, 0.14); }
.risk-pill--clickable { border: 0; cursor: pointer; font-family: inherit; transition: transform 0.12s ease, opacity 0.12s ease; }
.risk-pill--clickable:hover { transform: translateY(-1px); opacity: 0.9; }
.risk-empty-btn { border: 0; background: transparent; color: var(--text-muted); cursor: pointer; padding: 2px 6px; border-radius: 4px; font-family: inherit; }
.risk-empty-btn:hover { background: rgba(128, 128, 128, 0.14); color: var(--text-color); }
.acc-weight--clickable { border: 0; background: transparent; cursor: pointer; padding: 2px 5px; border-radius: 4px; font-family: inherit; transition: background 0.12s ease, color 0.12s ease; }
.acc-weight--clickable:hover { background: rgba(37, 99, 235, 0.12); color: var(--primary-color); text-decoration: underline; }
.acc-empty-btn { border: 0; background: transparent; color: var(--text-muted); cursor: pointer; padding: 2px 6px; border-radius: 4px; font-family: inherit; }
.acc-empty-btn:hover { background: rgba(128, 128, 128, 0.14); color: var(--text-color); }

.cell-ind { display: flex; flex-direction: column; gap: 1px; }
.ind-l1 { font-size: 12.5px; font-weight: 600; color: var(--text-color); }
.ind-clickable { cursor: pointer; transition: color 0.15s; }
.ind-clickable:hover,
.ind-active { color: var(--primary-color); }
.ind-l2 { font-size: 11px; color: var(--text-muted); }

.cell-num { display: flex; flex-direction: column; align-items: flex-end; gap: 1px; }
.num-main {
  font-size: 13px; font-weight: 600;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  color: var(--text-color);
}
.num-main-sm {
  font-size: 12.5px; font-weight: 600;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}
.added-price-line {
  white-space: nowrap;
}
.num-sub {
  font-size: 11px; font-weight: 600;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}
.num-ref {
  font-size: 10px; color: var(--text-muted);
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}
.mono-val {
  font-size: 12px;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

/* 评分胶囊 */
.score-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 38px;
  padding: 2px 6px;
  border-radius: 6px;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 12px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}
.score-high { color: var(--success-color); background: rgba(5, 150, 105, 0.12); }
.score-mid  { color: var(--warning-color); background: rgba(217, 119, 6, 0.12); }
.score-low  { color: var(--text-secondary); background: rgba(128, 128, 128, 0.12); }

.chg-up  { color: var(--danger-color); }
.chg-dn  { color: var(--success-color); }
.chg-neu { color: var(--text-secondary); }
.val-highlight { color: var(--primary-color); }
.text-muted { color: var(--text-muted); }

.pe-loss-tag {
  display: inline-block;
  padding: 1px 6px;
  border-radius: 4px;
  font-size: 11px;
  line-height: 16px;
  background: rgba(245, 158, 11, 0.14);
  color: #fbbf24;
}
[data-theme="light"] .pe-loss-tag { color: #d97706; }

/* 风险等级胶囊（对齐估值选股） */
.risk-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 24px;
  padding: 1px 7px;
  border-radius: 5px;
  font-size: 11.5px;
  font-weight: 600;
  cursor: help;
}
.risk-low    { color: var(--success-color); background: rgba(5, 150, 105, 0.12); }
.risk-medium { color: var(--warning-color); background: rgba(217, 119, 6, 0.12); }
.risk-high   { color: var(--danger-color);  background: rgba(239, 68, 68, 0.14); }

.acc-col-header { font-size: 11px; }
.acc-weight {
  font-size: 12px;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  color: var(--text-secondary);
}

.note-text {
  font-size: 12px;
  color: var(--text-muted);
  cursor: pointer;
  display: block;
  max-width: 140px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.note-text:hover { color: var(--text-color); }

/* 极简行操作按钮（对齐持仓分析） */
.row-action-btn {
  padding: 3px 6px;
  border-radius: 5px;
  background: transparent;
  border: none;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  font-family: inherit;
  transition: color 0.15s ease, background 0.15s ease;
}
.row-action-btn--danger { color: var(--text-muted); }
.row-action-btn--danger:hover {
  color: var(--danger-color);
  background: rgba(220, 38, 38, 0.08);
}

.empty-tip { padding: 48px 20px; display: flex; justify-content: center; }
.mobile-table-hint { display: none; }
@media (max-width: 700px) {
  .wl-topbar { gap: 8px; }
  .wl-topbar-left, .wl-topbar-right { width: 100%; }
  .filter-input, .add-search-input { width: 100%; box-sizing: border-box; }
  .mobile-table-hint { display: block; margin: 0 0 8px; color: var(--text-secondary); font-size: 12px; }
}
</style>
