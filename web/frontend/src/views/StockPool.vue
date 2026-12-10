<template>
  <div class="stock-pool-page">

    <!-- ── 顶栏右上角核心指标：Teleport 注入 App.vue 的 #header-right-slot（对齐持仓分析） ── -->
    <Teleport to="#header-right-slot" v-if="headerSlotReady && isRouteActive">
      <div class="sp-top-stats">
        <div class="sp-top-stat">
          <span class="sp-top-label">
            <span class="signal-dot-inline" :class="signalLevel"></span>
            大盘 PB · {{ signalLabel || (marketLoadError ? '待更新' : '加载中') }}
          </span>
          <span class="sp-top-value">
            {{ marketPB != null ? Number(marketPB).toFixed(4) : '—' }}
          </span>
        </div>
        <span class="sp-top-divider"></span>
        <div class="sp-top-stat">
          <span class="sp-top-label">目标仓位</span>
          <span class="sp-top-value">{{ targetPositionPct || '—' }}</span>
        </div>
        <span class="sp-top-divider"></span>
        <div class="sp-top-stat">
          <span class="sp-top-label">优选池 / 高分≥85</span>
          <span class="sp-top-value">{{ tableData.length }} <small class="sp-top-sub">/ {{ topScoreCount }}</small></span>
        </div>
      </div>
    </Teleport>

    <!-- ── 单行顶部操作带（对齐持仓分析 .ha-topbar） ── -->
    <div class="sp-topbar">
      <div class="sp-topbar-left">
        <!-- 评分分段切换胶囊 -->
        <div class="sp-mode-tabs" role="tablist" aria-label="评分分段切换">
          <button
            v-for="t in poolTabs"
            :key="t.key"
            type="button"
            role="tab"
            class="sp-mode-tab"
            :class="{ 'is-active': activePoolTab === t.key }"
            :aria-selected="activePoolTab === t.key"
            @click="activePoolTab = t.key"
          >
            {{ t.label }}
            <span v-if="t.key !== 'all'" class="sp-tab-count">{{ poolTabCount(t.key) }}</span>
          </button>
        </div>

        <span class="sp-topbar-divider"></span>

        <!-- 搜索框（带 / 快捷键） -->
        <div class="search-wrap">
          <svg class="search-icon" viewBox="0 0 16 16" fill="none">
            <circle cx="6.5" cy="6.5" r="4.5" stroke="currentColor" stroke-width="1.3"/>
            <path d="M10 10l3.5 3.5" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>
          </svg>
          <input
            ref="searchInputRef"
            v-model="searchKeyword"
            class="search-input"
            placeholder="代码 / 名称 / 行业…"
          />
          <button v-if="searchKeyword" type="button" class="search-clear" @click="searchKeyword = ''" aria-label="清空搜索">×</button>
          <kbd v-else class="search-kbd" aria-hidden="true">/</kbd>
        </div>

        <!-- 一级行业筛选（点击表格一级行业亦可快捷筛选） -->
        <el-tag
          v-if="selectedIndustry"
          size="small"
          type="warning"
          effect="plain"
          closable
          @close="selectedIndustry = ''"
          style="cursor: default;"
        >{{ selectedIndustry }}</el-tag>
        <el-select
          v-else
          v-model="selectedIndustry"
          placeholder="行业筛选"
          clearable
          filterable
          size="small"
          class="sp-industry-select"
        >
          <el-option
            v-for="ind in industryOptions"
            :key="ind.name"
            :label="`${ind.name} (${ind.count})`"
            :value="ind.name"
          />
        </el-select>

        <!-- 快捷风险筛选胶囊 -->
        <div class="quick-filter" role="group" aria-label="风险快捷筛选">
          <button
            v-for="opt in RISK_FILTER_OPTIONS"
            :key="opt.key"
            type="button"
            class="qf-btn"
            :class="{ 'is-active': selectedRiskFilter === opt.key }"
            @click="selectedRiskFilter = opt.key"
          >
            {{ opt.label }}
            <span v-if="opt.key !== 'all' && riskFilterCounts[opt.key] > 0" class="qf-count">{{ riskFilterCounts[opt.key] }}</span>
          </button>
        </div>

        <!-- ROE_TTM 门槛筛选 -->
        <el-select
          v-model="minRoeFilter"
          size="small"
          style="width: 108px"
          title="按 ROE_TTM（PB / PE_TTM × 100%）筛选"
        >
          <el-option :value="0" label="ROE 全部" />
          <el-option :value="8" label="ROE ≥ 8%" />
          <el-option :value="10" label="ROE ≥ 10%" />
          <el-option :value="12" label="ROE ≥ 12%" />
        </el-select>

        <!-- 口径说明 tooltip -->
        <el-tooltip
          :content="scoringBasisTooltip"
          placement="bottom"
          effect="light"
          popper-class="basis-tip-popper"
        >
          <button type="button" class="basis-info-btn" aria-label="打分口径说明">ⓘ 口径</button>
        </el-tooltip>

        <!-- 筛选命中数 + 重置 -->
        <span v-if="hasActiveFilters" class="result-count">
          {{ filteredPool.length }} / {{ tableData.length }} 只
          <button type="button" class="reset-link" @click="resetFilters">重置</button>
        </span>
      </div>

      <div class="sp-topbar-right">
        <!-- 紧凑行情状态徽标 -->
        <span class="live-badge" :class="{ active: !!quoteStatus?.is_a_trading }">
          <span class="live-dot"></span>
          <template v-if="quoteStatus?.is_a_trading">A股盘中</template>
          <template v-else>非交易时段</template>
        </span>

        <!-- 操作按钮组（顺应操作顺序：先立即选股，再财务风险扫描） -->
        <div class="action-bar">
          <button
            type="button"
            class="action-btn action-btn--primary"
            :disabled="scanning"
            @click="scanPool"
          >
            {{ scanning ? '选股扫描中…' : '立即选股' }}
          </button>

          <el-tooltip
            content="基于本地通达信财报与中登周度质押数据，秒级刷新全市场风险库"
            placement="bottom"
            effect="light"
          >
            <button
              type="button"
              class="action-btn action-btn--secondary"
              :disabled="scanningRisk"
              @click="scanRisk(true)"
            >
              <template v-if="scanningRisk">
                风险扫描中<span v-if="riskScanTotal > 0"> {{ riskScanProgress }}/{{ riskScanTotal }}</span>…
              </template>
              <template v-else>
                全市场风险扫描
              </template>
            </button>
          </el-tooltip>

          <el-button
            type="primary"
            size="small"
            :disabled="preparingPoolAi || (!poolAiCurrentRunning && filteredPool.length === 0)"
            @click="runStockPoolAiDiagnosis(false)"
          >
            <el-icon v-if="poolAiCurrentRunning" class="is-loading"><Loading /></el-icon>
            <el-icon v-else><MagicStick /></el-icon>
            {{ poolAiCurrentRunning ? `AI 诊断中${poolAiElapsedSec > 0 ? ` (${poolAiElapsedSec}s)` : '…'}` : 'AI 深度诊断' }}
          </el-button>
        </div>
      </div>
    </div>

    <AiDiagnosisPanel
      title="估值选股池 AI 深度诊断（优中选优 · 价值陷阱排雷）"
      :drawer-title="`估值选股池深度诊断（${poolAiTask.accountId || currentAccountId || '未选账户'}）`"
      :visible="poolAiTask.visible"
      :loading="poolAiLoading"
      :elapsed-sec="poolAiElapsedSec"
      :context-label="poolAiTask.contextLabel"
      :context-stale="poolAiContextStale"
      :expired="aiDiagStore.isExpired(poolAiTask)"
      :error="poolAiTask.error"
      loading-text="正在基于当前筛选池与账户行业缺口生成横向对比与排雷报告，请稍候（通常需 30–90 秒）"
      :result="poolAiTask.result"
      :export-prefix="`估值选股AI诊断_${poolAiTask.accountId || currentAccountId || 'all'}`"
      id-prefix="sp-ai"
      @close="aiDiagStore.collapse('stock_pool', currentAccountId, spAiContextKey)"
      @rerun="runStockPoolAiDiagnosis(true)"
    />

    <!-- 首次加载骨架屏 -->
    <div v-if="loading && tableData.length === 0" class="loading-area">
      <el-skeleton :rows="10" animated />
    </div>

    <!-- ── 玻璃拟态数据表格（对齐持仓分析 .holdings-table-shell） ── -->
    <div v-else class="sp-table-shell" @wheel="handleTableWheel">
      <el-table
        ref="spTableRef"
        :data="filteredPool"
        class="sp-table"
        style="width: 100%"
        v-loading="loading && tableData.length > 0"
        :empty-text="!loading && tableData.length === 0 ? '当前优选池暂无候选标的，请点击右上角「立即选股」' : '无符合筛选条件的标的'"
        :default-sort="{ prop: 'score', order: 'descending' }"
        :row-class-name="getRowClass"
        @header-dragend="syncTableScroll"
        @sort-change="handleSpSortChange"
        @row-click="openDetail"
        border
      >
        <!-- 股票（固定左侧，点击打开个股投研工作台，预留持仓+自选双徽标空间） -->
        <el-table-column label="股票" width="142" fixed="left" prop="ts_code" sortable="custom">
          <template #default="{ row }">
            <div class="cell-stock cell-stock--clickable" title="点击查看 K线 · RPS · PB 及投研工作台" @click.stop="openWorkspace(row)">
              <div class="stk-name-row">
                <span class="stk-name">{{ row.name }}</span>
                <span v-if="isHeld(row.ts_code)" class="status-badge badge-held">持仓</span>
                <span v-if="isInWatchlist(row.ts_code)" class="status-badge badge-watch">自选</span>
              </div>
              <span class="stk-code">{{ row.ts_code }}</span>
            </div>
          </template>
        </el-table-column>

        <!-- 行业（点击 L1 快捷筛选 + 持仓占比） -->
        <el-table-column prop="industry" label="行业" min-width="92" sortable="custom">
          <template #default="{ row }">
            <div class="cell-ind">
              <div class="ind-top">
                <span
                  class="ind-l1"
                  :class="{
                    'ind-clickable': !!(row.tdx_l1 || row.industry),
                    'ind-active': !!(row.tdx_l1 || row.industry) && (row.tdx_l1 || row.industry) === selectedIndustry,
                  }"
                  title="点击按该行业筛选"
                  @click.stop="toggleIndustryFilter(row.tdx_l1 || row.industry)"
                >{{ row.tdx_l1 || '—' }}</span>
                <span v-if="getL1HoldingPct(row.tdx_l1)" class="ind-weight" title="当前账户该一级行业持仓占比">
                  {{ getL1HoldingPct(row.tdx_l1) }}
                </span>
              </div>
              <div class="ind-l2">{{ row.industry || '—' }}</div>
            </div>
          </template>
        </el-table-column>

        <!-- 1年评分 -->
        <el-table-column label="1年评分" min-width="74" prop="score" sortable="custom" align="center">
          <template #default="{ row }">
            <span v-if="row.score != null" class="score-pill" :class="getScorePillClass(row.score)">
              {{ formatScore(row.score) }}
            </span>
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- 3年评分 -->
        <el-table-column
          label="3年评分"
          min-width="74"
          prop="score_3y"
          sortable="custom"
          align="center"
        >
          <template #default="{ row }">
            <span v-if="row.score_3y != null" class="score-pill" :class="getScorePillClass(row.score_3y)">
              {{ formatScore(row.score_3y) }}
            </span>
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- 现价/涨跌 -->
        <el-table-column label="现价/涨跌" min-width="84" prop="latest" sortable="custom" align="right">
          <template #default="{ row }">
            <div class="cell-num" v-if="row.latest">
              <span class="num-main">{{ Number(row.latest).toFixed(2) }}</span>
              <span
                v-if="row._rt_change_pct != null"
                class="num-sub"
                :class="pctChangeClass(row._rt_change_pct, 2)"
              >
                {{ formatArrowPct(row._rt_change_pct, 2) }}
              </span>
              <span
                v-else-if="row.pct_chg != null"
                class="num-sub"
                :class="pctChangeClass(row.pct_chg, 2)"
              >
                {{ formatArrowPct(row.pct_chg, 2) }}
              </span>
            </div>
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- 涨幅1（距1年低点） -->
        <el-table-column label="距1年低" min-width="76" prop="rise_from_1y_low_pct" sortable="custom" align="right">
          <template #default="{ row }">
            <div class="cell-num" v-if="row.rise_from_1y_low_pct != null">
              <span :class="pctChangeClass(row.rise_from_1y_low_pct, 1)" class="num-main-sm">
                {{ formatSignedPct(row.rise_from_1y_low_pct, 1) }}
              </span>
              <span v-if="row.low_252d > 0" class="num-ref">¥{{ Number(row.low_252d).toFixed(2) }}</span>
            </div>
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- 涨幅3（距3年低点） -->
        <el-table-column label="距3年低" min-width="76" prop="rise_from_3y_low_pct" sortable="custom" align="right">
          <template #default="{ row }">
            <div class="cell-num" v-if="row.rise_from_3y_low_pct != null">
              <span :class="pctChangeClass(row.rise_from_3y_low_pct, 1)" class="num-main-sm">
                {{ formatSignedPct(row.rise_from_3y_low_pct, 1) }}
              </span>
              <span v-if="row.low_756d > 0" class="num-ref">¥{{ Number(row.low_756d).toFixed(2) }}</span>
            </div>
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- 涨幅最低（距历史低点） -->
        <el-table-column label="距历史低" min-width="78" prop="rise_from_all_low_pct" sortable="custom" align="right">
          <template #default="{ row }">
            <div class="cell-num" v-if="row.rise_from_all_low_pct != null">
              <span :class="pctChangeClass(row.rise_from_all_low_pct, 1)" class="num-main-sm">
                {{ formatSignedPct(row.rise_from_all_low_pct, 1) }}
              </span>
              <span v-if="row.low_all > 0" class="num-ref">¥{{ Number(row.low_all).toFixed(2) }}</span>
            </div>
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- PB / 锚点 PB -->
        <el-table-column prop="pb" label="PB/锚" min-width="68" sortable="custom" align="right">
          <template #default="{ row }">
            <div class="cell-num">
              <span class="val-highlight num-main-sm">{{ row.pb != null ? Number(row.pb).toFixed(2) : '—' }}</span>
              <span v-if="row.anchor_pb != null" class="num-ref">锚 {{ row.anchor_pb }}</span>
            </div>
          </template>
        </el-table-column>

        <!-- PE / 锚点 PE -->
        <el-table-column prop="pe" label="PE/锚" min-width="68" sortable="custom" align="right">
          <template #default="{ row }">
            <div class="cell-num">
              <span class="num-main-sm">{{ row.pe != null ? Number(row.pe).toFixed(2) : '—' }}</span>
              <span v-if="row.anchor_pe != null" class="num-ref">锚 {{ row.anchor_pe }}</span>
            </div>
          </template>
        </el-table-column>

        <!-- 扣非 PE_TTM 与盈利质量标记 -->
        <el-table-column prop="pe_deduct_ttm" label="扣非PE" min-width="82" sortable="custom" align="right">
          <template #header>
            <span title="扣非 PE_TTM = 总市值 / 扣非归母净利润(TTM)；标记：扣非 TTM ≤ 0 或 扣非/归母 < 50%（仅作提示，不改变打分）">扣非PE</span>
          </template>
          <template #default="{ row }">
            <div
              v-if="row.deduct_profit_flag === 'loss'"
              class="cell-num"
              :title="formatDeductTooltip(row)"
            >
              <span class="deduct-tag deduct-loss">{{ Number(row.deduct_profit_ttm) === 0 ? '扣非≤0' : '扣非亏' }}</span>
              <span v-if="row.deduct_profit_ratio_pct != null" class="num-ref">占 {{ formatDeductRatioLabel(row, 0) }}</span>
            </div>
            <div
              v-else-if="row.pe_deduct_ttm != null"
              class="cell-num"
              :title="formatDeductTooltip(row)"
            >
              <span class="num-main-sm" :class="row.deduct_profit_flag === 'low_ratio' ? 'val-warn' : ''">
                {{ Number(row.pe_deduct_ttm).toFixed(2) }}
              </span>
              <span
                v-if="row.deduct_profit_flag === 'low_ratio'"
                class="deduct-tag deduct-warn"
              >占 {{ formatDeductRatioLabel(row, 0) }}</span>
              <span
                v-else-if="row.deduct_profit_ratio_pct != null"
                class="num-ref"
              >占 {{ formatDeductRatioLabel(row, 0) }}</span>
            </div>
            <span v-else class="val-muted" :title="formatDeductTooltip(row)">—</span>
          </template>
        </el-table-column>

        <!-- ROE_TTM -->
        <el-table-column
          prop="roe_ttm"
          label="ROE"
          min-width="68"
          align="right"
          sortable="custom"
        >
          <template #header>
            <span title="ROE_TTM（%）= PB / PE_TTM × 100（≥12% 优 / <8% 偏低）">ROE</span>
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
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- 负债率 -->
        <el-table-column
          prop="debt_ratio_pct"
          label="负债率"
          min-width="68"
          align="right"
          sortable="custom"
        >
          <template #default="{ row }">
            <span v-if="row.debt_ratio_pct != null" class="mono-val" :class="row.ok_debt === 0 ? 'val-danger' : ''">
              {{ Number(row.debt_ratio_pct).toFixed(1) }}%
            </span>
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- 商誉% -->
        <el-table-column
          prop="goodwill_intangibles_pct"
          label="商誉"
          min-width="62"
          align="right"
          sortable="custom"
        >
          <template #default="{ row }">
            <span v-if="row.goodwill_intangibles_pct != null" class="mono-val" :class="row.ok_goodwill === 0 ? 'val-danger' : ''">
              {{ Number(row.goodwill_intangibles_pct).toFixed(1) }}%
            </span>
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- 质押率% -->
        <el-table-column
          prop="controller_pledge_pct"
          label="质押率"
          min-width="68"
          align="right"
          sortable="custom"
        >
          <template #default="{ row }">
            <span v-if="row.controller_pledge_pct != null" class="mono-val" :class="row.ok_pledge === 0 ? 'val-danger' : ''">
              {{ Number(row.controller_pledge_pct).toFixed(1) }}%
            </span>
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- 风险 -->
        <el-table-column prop="risk_level" label="风险" min-width="58" sortable="custom" align="center">
          <template #default="{ row }">
            <span v-if="row.risk_level" class="risk-pill" :class="`risk-${row.risk_level}`">
              {{ row.risk_level === 'low' ? '低' : row.risk_level === 'medium' ? '中' : '高' }}
            </span>
            <span v-else class="val-muted">—</span>
          </template>
        </el-table-column>

        <!-- 操作：一键加入自选 -->
        <el-table-column label="操作" width="60" align="center">
          <template #default="{ row }">
            <span v-if="isInWatchlist(row.ts_code)" class="row-watch-done" title="已在自选股跟踪列表">已自选</span>
            <button
              v-else
              type="button"
              class="row-watch-btn"
              :disabled="isAddingWatchlist(row.ts_code)"
              @click.stop="addToWatchlist(row)"
            >
              {{ isAddingWatchlist(row.ts_code) ? '…' : '+自选' }}
            </button>
          </template>
        </el-table-column>
      </el-table>

      <!-- 吸底水平滚动条 -->
      <div v-show="hasHorizontalOverflow" class="sticky-x-scrollbar" role="region" aria-label="估值选股水平滚动条">
        <button type="button" class="sticky-x-arrow" :disabled="tableScrollLeft <= 1" aria-label="向左滑动" @click="scrollTableHorizontally(-320)">‹</button>
        <div ref="stickyScrollbarRef" class="sticky-x-track" @scroll="onStickyScroll">
          <div class="sticky-x-spacer" :style="{ width: spacerWidth + 'px' }"></div>
        </div>
        <button type="button" class="sticky-x-arrow" :disabled="tableScrollLeft >= tableMaxScrollLeft - 1" aria-label="向右滑动" @click="scrollTableHorizontally(320)">›</button>
      </div>
    </div>

    <!-- ── 个股详情抽屉 ── -->
    <el-drawer
      v-model="drawerVisible"
      :title="selectedStock ? selectedStock.name : ''"
      direction="rtl"
      size="430px"
      class="stock-detail-drawer"
    >
      <template v-if="selectedStock">
        <div class="detail-header">
          <div class="detail-meta">
            <span class="detail-code">{{ selectedStock.ts_code }}</span>
            <span class="detail-industry">
              {{ selectedStock.tdx_l1 || '—' }}
              <template v-if="selectedStock.industry && selectedStock.industry !== selectedStock.tdx_l1">
                &nbsp;/&nbsp;{{ selectedStock.industry }}
              </template>
            </span>
          </div>
          <div class="detail-actions">
            <el-button
              size="small"
              :type="isInWatchlist(selectedStock.ts_code) ? 'success' : 'default'"
              :plain="isInWatchlist(selectedStock.ts_code)"
              :disabled="isInWatchlist(selectedStock.ts_code)"
              :loading="isAddingWatchlist(selectedStock.ts_code)"
              @click="addToWatchlist(selectedStock)"
            >
              {{ isInWatchlist(selectedStock.ts_code) ? '已在自选' : '+ 自选' }}
            </el-button>
            <el-button size="small" @click="copyCode(selectedStock.ts_code)">复制代码</el-button>
            <el-button size="small" type="primary" @click="openF10(selectedStock.ts_code)">同花顺 F10</el-button>
          </div>
        </div>

        <!-- 双评分摘要条 -->
        <div class="detail-summary">
          <div class="summary-item">
            <div class="summary-value" :style="{ color: getScoreColor(selectedStock.score) }">
              {{ selectedStock.score }}%
            </div>
            <div class="summary-label">评分（1年低点）</div>
          </div>
          <div class="summary-divider"></div>
          <div class="summary-item">
            <div class="summary-value" :style="{ color: selectedStock.score_3y != null ? getScoreColor(selectedStock.score_3y) : 'var(--text-muted)' }">
              {{ selectedStock.score_3y != null ? selectedStock.score_3y + '%' : '—' }}
            </div>
            <div class="summary-label">评分（3年低点）</div>
          </div>
          <div class="summary-divider"></div>
          <div class="summary-item">
            <span v-if="selectedStock.risk_level" class="risk-pill" :class="`risk-${selectedStock.risk_level}`">
              {{ selectedStock.risk_level === 'low' ? '低风险' : selectedStock.risk_level === 'medium' ? '中风险' : '高风险' }}
            </span>
            <span v-else class="val-muted" style="font-size:12px">未评估</span>
            <div class="summary-label" style="margin-top:4px">风险等级</div>
          </div>
        </div>

        <!-- 价格信息 -->
        <div class="price-row" v-if="selectedStock.latest">
          <div class="pr-item">
            <div class="pr-val">{{ Number(selectedStock.latest).toFixed(2) }}</div>
            <div class="pr-label">最新价</div>
          </div>
          <div class="pr-item" v-if="selectedStock.rise_from_1y_low_pct != null">
            <div class="pr-val" :class="pctChangeClass(selectedStock.rise_from_1y_low_pct, 1)">
              {{ formatSignedPct(selectedStock.rise_from_1y_low_pct, 1) }}
            </div>
            <div class="pr-label">距1年低 ¥{{ Number(selectedStock.low_252d).toFixed(2) }}</div>
          </div>
          <div class="pr-item" v-if="selectedStock.rise_from_all_low_pct != null">
            <div class="pr-val" :class="pctChangeClass(selectedStock.rise_from_all_low_pct, 1)">
              {{ formatSignedPct(selectedStock.rise_from_all_low_pct, 1) }}
            </div>
            <div class="pr-label">距历史低 ¥{{ Number(selectedStock.low_all).toFixed(2) }}</div>
          </div>
        </div>

        <!-- 四项评分卡 -->
        <div class="score-cards">
          <div class="score-card">
            <div class="sc-header">
              <span class="sc-label">PB 评分</span>
              <span class="sc-value" :style="{ color: getSubScoreColor(selectedStock.pb_score) }">{{ selectedStock.pb_score ?? '—' }}</span>
            </div>
            <el-progress v-if="selectedStock.pb_score != null" :percentage="selectedStock.pb_score"
              :color="getSubScoreColor(selectedStock.pb_score)" :show-text="false" :stroke-width="5" />
            <div class="sc-detail">
              当前 PB <strong>{{ selectedStock.pb != null ? Number(selectedStock.pb).toFixed(2) : '—' }}</strong>
              &nbsp;·&nbsp;锚点 PB <strong>{{ selectedStock.anchor_pb ?? '—' }}</strong>
            </div>
          </div>

          <div class="score-card">
            <div class="sc-header">
              <span class="sc-label">PE 评分</span>
              <span class="sc-value" :style="{ color: getSubScoreColor(selectedStock.pe_score) }">{{ selectedStock.pe_score ?? '—' }}</span>
            </div>
            <el-progress v-if="selectedStock.pe_score != null" :percentage="selectedStock.pe_score"
              :color="getSubScoreColor(selectedStock.pe_score)" :show-text="false" :stroke-width="5" />
            <div class="sc-detail">
              当前 PE(TTM) <strong>{{ selectedStock.pe != null ? Number(selectedStock.pe).toFixed(2) : '—' }}</strong>
              <template v-if="selectedStock.anchor_pe != null">
                &nbsp;·&nbsp;锚点 PE <strong>{{ selectedStock.anchor_pe }}</strong>
              </template>
            </div>
            <div
              v-if="selectedStock.deduct_profit_flag === 'loss' || selectedStock.pe_deduct_ttm != null"
              class="sc-detail sc-detail--sub"
              :title="formatDeductTooltip(selectedStock)"
            >
              扣非 PE(TTM)
              <span v-if="selectedStock.deduct_profit_flag === 'loss'" class="deduct-tag deduct-loss">
                {{ Number(selectedStock.deduct_profit_ttm) === 0 ? '扣非≤0' : '扣非亏损' }}
              </span>
              <strong v-else :class="selectedStock.deduct_profit_flag === 'low_ratio' ? 'val-warn' : ''">
                {{ Number(selectedStock.pe_deduct_ttm).toFixed(2) }}
              </strong>
              <template v-if="selectedStock.deduct_profit_ratio_pct != null">
                &nbsp;·&nbsp;扣非/归母
                <span :class="selectedStock.deduct_profit_flag === 'low_ratio' ? 'deduct-tag deduct-warn' : ''">
                  {{ formatDeductRatioLabel(selectedStock, 1) }}
                </span>
              </template>
            </div>
          </div>

          <div class="score-card">
            <div class="sc-header">
              <span class="sc-label">距低点评分（1年）</span>
              <span class="sc-value" :style="{ color: getSubScoreColor(selectedStock.dist_score) }">{{ selectedStock.dist_score ?? '—' }}</span>
            </div>
            <el-progress v-if="selectedStock.dist_score != null" :percentage="selectedStock.dist_score"
              :color="getSubScoreColor(selectedStock.dist_score)" :show-text="false" :stroke-width="5" />
            <div class="sc-detail">
              距1年低点
              <span v-if="selectedStock.rise_from_1y_low_pct != null"
                :class="pctChangeClass(selectedStock.rise_from_1y_low_pct, 1)">
                {{ formatSignedPct(selectedStock.rise_from_1y_low_pct, 1) }}
              </span>
              <span v-if="selectedStock.low_252d > 0"> (¥{{ Number(selectedStock.low_252d).toFixed(2) }})</span>
            </div>
          </div>

          <div class="score-card">
            <div class="sc-header">
              <span class="sc-label">距低点评分（3年）</span>
              <span class="sc-value" :style="{ color: getSubScoreColor(selectedStock.dist_score_3y) }">{{ selectedStock.dist_score_3y ?? '—' }}</span>
            </div>
            <el-progress v-if="selectedStock.dist_score_3y != null" :percentage="selectedStock.dist_score_3y"
              :color="getSubScoreColor(selectedStock.dist_score_3y)" :show-text="false" :stroke-width="5" />
            <div class="sc-detail">
              距3年低点
              <span v-if="selectedStock.rise_from_3y_low_pct != null"
                :class="pctChangeClass(selectedStock.rise_from_3y_low_pct, 1)">
                {{ formatSignedPct(selectedStock.rise_from_3y_low_pct, 1) }}
              </span>
              <span v-if="selectedStock.low_756d > 0"> (¥{{ Number(selectedStock.low_756d).toFixed(2) }})</span>
            </div>
          </div>
        </div>

        <!-- 风险指标 -->
        <div class="risk-detail" v-if="selectedStock.risk_level">
          <div class="rd-title">风险指标</div>
          <div class="rd-row">
            <span class="rd-label">资产负债率</span>
            <span :class="selectedStock.ok_debt === 0 ? 'val-danger' : 'val-ok'">
              {{ selectedStock.debt_ratio_pct != null ? Number(selectedStock.debt_ratio_pct).toFixed(1) + '%' : '—' }}
              <span class="rd-flag" v-if="selectedStock.ok_debt === 0">⚠ 偏高</span>
            </span>
          </div>
          <div class="rd-row">
            <span class="rd-label">商誉/无形资产占比</span>
            <span :class="selectedStock.ok_goodwill === 0 ? 'val-danger' : 'val-ok'">
              {{ selectedStock.goodwill_intangibles_pct != null ? Number(selectedStock.goodwill_intangibles_pct).toFixed(1) + '%' : '—' }}
              <span class="rd-flag" v-if="selectedStock.ok_goodwill === 0">⚠ 偏高</span>
            </span>
          </div>
          <div class="rd-row">
            <span class="rd-label">控股股东质押率</span>
            <span :class="selectedStock.ok_pledge === 0 ? 'val-danger' : 'val-ok'">
              {{ selectedStock.controller_pledge_pct != null ? Number(selectedStock.controller_pledge_pct).toFixed(1) + '%' : '—' }}
              <span class="rd-flag" v-if="selectedStock.ok_pledge === 0">⚠ 偏高</span>
            </span>
          </div>
        </div>

        <!-- AI 风险分析 -->
        <div class="detail-section" style="margin-top: 16px;">
          <div class="detail-label" style="display: flex; align-items: center; gap: 8px; margin-bottom: 8px;">
            <span>AI 风险分析</span>
            <el-button
              v-if="!aiAnalyzing"
              size="small"
              type="primary"
              :disabled="!selectedStock"
              @click="runAiAnalysis(selectedStock.ts_code, selectedStock.name)"
            >开始分析</el-button>
            <el-button v-else size="small" type="danger" @click="stopAnalysis">停止</el-button>
          </div>
          <div v-if="aiError" style="color: var(--el-color-danger); font-size: 13px; padding: 4px 0;">{{ aiError }}</div>
          <pre v-if="aiResult" class="ai-result">{{ aiResult }}</pre>
          <div v-if="aiAnalyzing && !aiResult" style="color: var(--el-color-info); font-size: 13px; padding: 4px 0;">正在分析中，请稍候（模型冷启动约 1-2 分钟）...</div>
        </div>
      </template>
    </el-drawer>

    <!-- 全站统一「个股投研工作台」右侧全高抽屉 -->
    <StockWorkspaceDrawer
      v-model:visible="workspaceVisible"
      context="stock_pool"
      :stock="workspaceStock"
      :stock-list="filteredPool"
      @select-stock="(row) => { workspaceStock = normalizePoolStock(row) }"
      @trade-success="handleDrawerTradeSuccess"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, nextTick, onMounted, onActivated, onDeactivated, onBeforeUnmount } from 'vue'
import { useStickyTableHorizontalScroll } from '../composables/useStickyTableHorizontalScroll'
import { holdingsService, getAccountRevision, notifyHoldingsChanged, strategyRevision, watchlistRevision } from '../services/holdings'
import { storeToRefs } from 'pinia'
import api, { userMessage } from '../api'
import { ElMessage } from 'element-plus'
import { Loading, MagicStick } from '@element-plus/icons-vue'
import { useAccountStore } from '../stores/account'
import { useAiDiagnosisStore } from '../stores/aiDiagnosis'
import { quotesService } from '../services/quotes'
import { stockPoolService } from '../services/stockPool'
import { strategyService } from '../services/strategy'
import { watchlistService } from '../services/watchlist'
import { useAiAnalysis } from '../composables/useAiAnalysis'
import { useSmartPolling } from '../composables/useSmartPolling'
import AiDiagnosisPanel from '../components/AiDiagnosisPanel.vue'
import StockWorkspaceDrawer from '../components/StockWorkspaceDrawer.vue'
import { isDelistedStock } from '../utils/stockStatus'

defineOptions({ name: 'StockPool' })

const { aiAnalyzing, aiResult, aiError, runAiAnalysis, stopAnalysis } = useAiAnalysis()

// 顶栏 Teleport 挂载控制（keep-alive 切换时卸载，避免串页）
const headerSlotReady = ref(false)
const isRouteActive = ref(true)

const loading = ref(false)
const scanning = ref(false)
const scanningRisk = ref(false)
const addingWatchlist = ref(false)
const searchInputRef = ref<HTMLInputElement | null>(null)
const tableData = ref<any[]>([])
const lastUpdate = ref('')

// 市场信号灯
const marketPB = ref<number | null>(null)
const targetPositionPct = ref<string>('')
const marketLoadError = ref(false)

// 账户 & 行业持仓 & 持仓/自选集合
const accountStore = useAccountStore()
const { currentAccountId } = storeToRefs(accountStore)
const l1HoldingMap = ref<Record<string, number>>({})
const l1HoldingCountMap = ref<Record<string, number>>({})
const holdingCodeSet = ref<Set<string>>(new Set())
const watchlistCodeSet = ref<Set<string>>(new Set())
const l1HoldingsLoading = ref(false)
const l1HoldingsStatus = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
const l1LoadedAccountId = ref('')
const l1LoadedHoldingsRev = ref(-1)
const wlCodesStatus = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
const wlCodesLoadedRev = ref(-1)

// 筛选与排序
const searchKeyword = ref('')
const selectedIndustry = ref('')
type RiskFilterKey = 'all' | 'low' | 'no_high' | 'high'
const selectedRiskFilter = ref<RiskFilterKey>('all')
const minRoeFilter = ref<number>(0)
const spSortState = ref<{ prop: string; order: 'ascending' | 'descending' } | null>({
  prop: 'score',
  order: 'descending',
})
const handleSpSortChange = ({ prop, order }: { prop?: string; order?: 'ascending' | 'descending' | null }) => {
  spSortState.value = prop && order ? { prop, order } : null
}
const RISK_FILTER_OPTIONS: Array<{ key: RiskFilterKey; label: string }> = [
  { key: 'all', label: '全风险' },
  { key: 'low', label: '低风险' },
  { key: 'no_high', label: '排高风险' },
  { key: 'high', label: '高风险' },
]

// 详情抽屉
const drawerVisible = ref(false)
const selectedStock = ref<any>(null)
const workspaceVisible = ref(false)
const workspaceStock = ref<any>(null)

const aiDiagStore = useAiDiagnosisStore()
const poolAiTask = computed(() => aiDiagStore.getTask('stock_pool', currentAccountId.value, spAiContextKey.value))
const poolAiLoading = computed(() => poolAiTask.value.status === 'running')
const poolAiCurrentRunning = computed(() => poolAiLoading.value && poolAiTask.value.contextKey === spAiContextKey.value)
const poolAiElapsedSec = computed(() => aiDiagStore.getElapsedSec('stock_pool', currentAccountId.value, spAiContextKey.value))
const poolAiContextStale = computed(
  () => Boolean(poolAiTask.value.contextKey && poolAiTask.value.contextKey !== spAiContextKey.value),
)
const preparingPoolAi = ref(false)

async function runStockPoolAiDiagnosis(force = false) {
  if (preparingPoolAi.value) return
  // 同一账户同条件后台运行中且非强制重跑：直接恢复面板
  if (poolAiLoading.value && !force && poolAiTask.value.contextKey === spAiContextKey.value) {
    await aiDiagStore.triggerOrResume('stock_pool', {
      contextKey: spAiContextKey.value,
      accountId: currentAccountId.value || '',
      contextLabel: poolAiTask.value.contextLabel,
      force: false,
      runner: async () => poolAiTask.value.result || {},
    })
    return
  }
  const targetAccId = currentAccountId.value || ''
  const needHoldingsSync = Boolean(
    targetAccId &&
      (l1HoldingsStatus.value !== 'ready' ||
        l1LoadedAccountId.value !== targetAccId ||
        l1LoadedHoldingsRev.value !== getAccountRevision(targetAccId)),
  )
  const needWatchlistSync =
    wlCodesStatus.value !== 'ready' || wlCodesLoadedRev.value !== watchlistRevision.value
  if (needHoldingsSync || needWatchlistSync) {
    preparingPoolAi.value = true
    try {
      const jobs: Promise<any>[] = []
      if (needHoldingsSync) {
        jobs.push(fetchL1Holdings(l1LoadedHoldingsRev.value !== getAccountRevision(targetAccId)))
      }
      if (needWatchlistSync) {
        jobs.push(fetchWatchlistCodes())
      }
      await Promise.all(jobs)
    } finally {
      preparingPoolAi.value = false
    }
    if (
      targetAccId &&
      (targetAccId !== (currentAccountId.value || '') ||
        l1HoldingsStatus.value !== 'ready' ||
        l1LoadedAccountId.value !== targetAccId ||
        l1LoadedHoldingsRev.value !== getAccountRevision(targetAccId))
    ) {
      ElMessage.warning('当前账户持仓尚未就绪，暂无法生成准确的 AI 诊断（避免误判行业空缺），请稍后重试')
      return
    }
    if (wlCodesStatus.value !== 'ready' || wlCodesLoadedRev.value !== watchlistRevision.value) {
      ElMessage.warning('自选股状态尚未同步完成，暂无法生成准确的 AI 诊断，请稍后重试')
      return
    }
  }
  const totalCount = filteredPool.value.length
  if (totalCount === 0) {
    ElMessage.warning('当前筛选结果为空，请先调整筛选条件')
    return
  }
  const accId = currentAccountId.value || null
  const accName = accountStore.currentAccount?.name || accId || '未选账户'
  const parts: string[] = []
  if (activePoolTab.value && activePoolTab.value !== 'all') parts.push(`评分段=${activePoolTab.value}`)
  if (selectedIndustry.value) parts.push(`行业=${selectedIndustry.value}`)
  if (selectedRiskFilter.value !== 'all') parts.push(`风险=${selectedRiskFilter.value}`)
  if (minRoeFilter.value > 0) parts.push(`ROE≥${minRoeFilter.value}%`)
  if (searchKeyword.value.trim()) parts.push(`关键词=${searchKeyword.value.trim()}`)
  const filterSummary = parts.length > 0 ? parts.join(' · ') : '全量估值选股池'
  const sortSummary = spSortState.value
    ? `${spSortState.value.prop} (${spSortState.value.order})`
    : '当前表格顺序'
  const payloadItems = filteredPool.value.slice(0, 45).map((r: any) => {
    const l1 = r.industry_l1 || r.tdx_l1 || ''
    return {
      ts_code: r.ts_code,
      name: r.name,
      industry_l1: l1,
      score: r.score,
      latest: r.latest,
      pb: r.pb,
      pe: r.pe,
      roe_ttm: r.roe_ttm,
      rise_from_1y_low_pct: r.rise_from_1y_low_pct,
      risk_level: r.risk_level,
      debt_ratio_pct: r.debt_ratio_pct,
      goodwill_intangibles_pct: r.goodwill_intangibles_pct,
      pledge_ratio_pct: r.controller_pledge_pct ?? r.pledge_ratio_pct ?? null,
      is_held: holdingCodeSet.value.has(String(r.ts_code || '').toUpperCase()),
      in_watchlist: watchlistCodeSet.value.has(String(r.ts_code || '').toUpperCase()),
      l1_holding_count: accId && l1 ? (l1HoldingCountMap.value[l1] ?? 0) : null,
    }
  })
  await aiDiagStore.triggerOrResume('stock_pool', {
    contextKey: spAiContextKey.value,
    accountId: accId || '',
    contextLabel: `${accName} · ${filterSummary}`,
    force,
    runner: async () => {
      const res = await strategyService.diagnoseStockPoolAi({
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

const normalizePoolStock = (row: any) =>
  row ? { ...row, industry_l1: row.industry_l1 || row.tdx_l1 || '' } : null

const openWorkspace = (row: any) => {
  if (isDelistedStock(row)) {
    ElMessage.warning(`${row.name || row.ts_code}（${row.ts_code}）已退市`)
    return
  }
  workspaceStock.value = normalizePoolStock(row)
  workspaceVisible.value = true
}

// 实时行情交易状态（盘中 8s / 非交易时段 60s）
const quoteStatus = ref<{ is_a_trading?: boolean; is_hk_trading?: boolean } | null>(null)

// 财务风险扫描进度
const riskScanProgress = ref(0)
const riskScanTotal = ref(0)
let riskScanPoller: ReturnType<typeof setInterval> | null = null

// 打分配置
interface ScoringConfig {
  weights: { pb: number; pe_ttm: number; distance_from_1y_low: number }
  distance_buckets: Array<{ max?: number; min?: number; score?: number; else?: number }>
  distance_direction?: 'lower_better' | 'higher_better' | string
  min_total_score?: number
}
const scoringConfig = ref<ScoringConfig | null>(null)

const minScoreLabel = computed(() => scoringConfig.value?.min_total_score ?? 70)
const weightsFormulaLabel = computed(() => {
  const w = scoringConfig.value?.weights
  const pbPct = Math.round((w?.pb ?? 0.4) * 100)
  const pePct = Math.round((w?.pe_ttm ?? 0.4) * 100)
  const distPct = Math.round((w?.distance_from_1y_low ?? 0.2) * 100)
  return `PB×${pbPct}% + PE×${pePct}% + 距低点×${distPct}%`
})

const scoringBasisTooltip = computed(() => {
  const upd = lastUpdate.value ? `；上次更新 ${lastUpdate.value}` : ''
  return `筛选胜算评分 ≥ ${minScoreLabel.value} 的优质标的（${weightsFormulaLabel.value}）${upd}`
})

const topScoreCount = computed(() => tableData.value.filter(r => (r.score ?? 0) >= 85).length)

const calcWeightedScore = (
  pbScore: number | null | undefined,
  peScore: number | null | undefined,
  distVal: number | null | undefined,
): number | null => {
  if (distVal == null || !Number.isFinite(Number(distVal))) return null
  const w = scoringConfig.value?.weights
  const wPb = w?.pb ?? 0.4
  const wPe = w?.pe_ttm ?? 0.4
  const wDist = w?.distance_from_1y_low ?? 0.2
  const parts: Array<[number, number]> = []
  if (pbScore != null && Number.isFinite(Number(pbScore)) && wPb > 0) parts.push([wPb, Number(pbScore)])
  if (peScore != null && Number.isFinite(Number(peScore)) && wPe > 0) parts.push([wPe, Number(peScore)])
  if (wDist > 0) parts.push([wDist, Number(distVal)])
  const wSum = parts.reduce((acc, [wt]) => acc + wt, 0)
  if (wSum <= 0) return null
  return Math.round((parts.reduce((acc, [wt, sc]) => acc + wt * sc, 0) / wSum) * 10) / 10
}

const signalLevel = computed(() => {
  if (!marketPB.value) return 'signal-gray'
  if (marketPB.value < 2.0) return 'signal-green'
  if (marketPB.value < 2.5) return 'signal-yellow'
  return 'signal-red'
})

const signalLabel = computed(() => {
  if (!marketPB.value) return ''
  if (marketPB.value < 2.0) return '买入区间'
  if (marketPB.value < 2.5) return '观望'
  return '高估区间'
})

const fetchMarketSignal = async () => {
  try {
    const res = await api.get('/api/market/current', { silentErrorToast: true } as any)
    if (res.data.status === 'success' && res.data.data?.pb != null) {
      marketPB.value = res.data.data.pb
      targetPositionPct.value = res.data.data.target_position_pct ?? ''
      marketLoadError.value = false
    } else {
      marketPB.value = null
      targetPositionPct.value = ''
      marketLoadError.value = true
    }
  } catch {
    marketPB.value = null
    targetPositionPct.value = ''
    marketLoadError.value = true
  }
}

const fetchScoringConfig = async () => {
  try {
    const res = await stockPoolService.getScoringConfig()
    if (res.data?.weights) scoringConfig.value = res.data as ScoringConfig
  } catch {
    // fallback to defaults
  }
}

let l1ReqId = 0
let l1ReqAccId = ''
let l1ReqRev = -1

const fetchL1Holdings = async (force = false) => {
  const accId = currentAccountId.value
  const reqId = ++l1ReqId
  if (!accId) {
    l1ReqAccId = ''
    l1ReqRev = -1
    l1HoldingsLoading.value = false
    l1HoldingsStatus.value = 'ready'
    l1LoadedAccountId.value = ''
    l1LoadedHoldingsRev.value = getAccountRevision('')
    l1HoldingMap.value = {}
    l1HoldingCountMap.value = {}
    holdingCodeSet.value = new Set()
    lastL1AccountId = ''
    lastL1Rev = getAccountRevision('')
    return
  }
  const reqRev = getAccountRevision(accId)
  l1ReqAccId = accId
  l1ReqRev = reqRev
  l1HoldingsLoading.value = true
  l1HoldingsStatus.value = 'loading'
  try {
    const res = await holdingsService.analyzeHoldings(accId, { force })
    if (reqId !== l1ReqId || accId !== currentAccountId.value) return
    if (getAccountRevision(accId) !== reqRev) {
      if (pageActive) {
        await fetchL1Holdings(true)
      } else {
        l1HoldingsStatus.value = 'idle'
      }
      return
    }
    if (res.data.status === 'success') {
      const stats: any[] = res.data.industry_l1_stats || []
      const map: Record<string, number> = {}
      stats.forEach((s: any) => {
        if (s.industry && s.actual_weight) {
          map[s.industry] = s.actual_weight
        }
      })
      l1HoldingMap.value = map
      const holdings: any[] = res.data.holdings || []
      const countMap: Record<string, number> = {}
      holdings.forEach((h: any) => {
        if (Number(h.quantity || 0) <= 0) return
        const ind = h.industry_l1 || h.tdx_l1 || ''
        if (ind) countMap[ind] = (countMap[ind] || 0) + 1
      })
      l1HoldingCountMap.value = countMap
      holdingCodeSet.value = new Set(
        holdings
          .filter((h: any) => Number(h.quantity || 0) > 0)
          .map((h: any) => String(h.ts_code || '').toUpperCase())
          .filter(Boolean)
      )
      l1HoldingsStatus.value = 'ready'
      l1LoadedAccountId.value = accId
      l1LoadedHoldingsRev.value = reqRev
      lastL1AccountId = accId
      lastL1Rev = reqRev
    } else if (res.data?.status === 'warning') {
      // 纯现金空持仓账户（接口返回 warning + 空 holdings）属于已确认空仓，而非加载失败
      l1HoldingMap.value = {}
      l1HoldingCountMap.value = {}
      holdingCodeSet.value = new Set()
      l1HoldingsStatus.value = 'ready'
      l1LoadedAccountId.value = accId
      l1LoadedHoldingsRev.value = reqRev
      lastL1AccountId = accId
      lastL1Rev = reqRev
    } else {
      l1HoldingsStatus.value = 'error'
    }
  } catch {
    if (reqId !== l1ReqId || accId !== currentAccountId.value) return
    l1HoldingsStatus.value = 'error'
  } finally {
    if (reqId === l1ReqId) l1HoldingsLoading.value = false
  }
}

const handleDrawerTradeSuccess = (affectedAccountId?: string) => {
  const affected = (typeof affectedAccountId === 'string' && affectedAccountId) || currentAccountId.value || ''
  if (affected) notifyHoldingsChanged(affected)
  if (!affected || affected === (currentAccountId.value || '')) fetchL1Holdings(true)
}

let wlCodesReqId = 0
let wlCodesReqRev = -1

const fetchWatchlistCodes = async () => {
  const reqId = ++wlCodesReqId
  const reqRev = watchlistRevision.value
  wlCodesReqRev = reqRev
  wlCodesStatus.value = 'loading'
  try {
    const res = await watchlistService.getCodes()
    if (reqId !== wlCodesReqId) return
    if (watchlistRevision.value !== reqRev) {
      if (pageActive) {
        await fetchWatchlistCodes()
      } else {
        wlCodesStatus.value = 'idle'
      }
      return
    }
    if (res.data?.status === 'success' && Array.isArray(res.data.codes)) {
      watchlistCodeSet.value = new Set(
        res.data.codes.map((code: string) => String(code || '').toUpperCase()).filter(Boolean)
      )
      wlCodesLoadedRev.value = reqRev
      wlCodesStatus.value = 'ready'
    } else {
      wlCodesStatus.value = 'error'
    }
  } catch {
    if (reqId !== wlCodesReqId) return
    wlCodesStatus.value = 'error'
  }
}

const addingWatchlistCodes = ref<Set<string>>(new Set())

const isHeld = (tsCode?: string): boolean => Boolean(tsCode && holdingCodeSet.value.has(tsCode.toUpperCase()))
const isInWatchlist = (tsCode?: string): boolean => Boolean(tsCode && watchlistCodeSet.value.has(tsCode.toUpperCase()))
const isAddingWatchlist = (tsCode?: string): boolean => Boolean(tsCode && addingWatchlistCodes.value.has(tsCode.toUpperCase()))

const addToWatchlist = async (stock: any) => {
  const code = String(stock?.ts_code || '').toUpperCase()
  if (!code || isAddingWatchlist(code) || isInWatchlist(code)) return
  const adding = new Set(addingWatchlistCodes.value)
  adding.add(code)
  addingWatchlistCodes.value = adding
  addingWatchlist.value = true
  const revBefore = watchlistRevision.value
  try {
    await watchlistService.addItem(stock.ts_code, stock.name || '', '来自估值选股')
    wlCodesReqId++
    const next = new Set(watchlistCodeSet.value)
    next.add(code)
    watchlistCodeSet.value = next
    if (wlCodesStatus.value === 'ready' && wlCodesLoadedRev.value === revBefore) {
      wlCodesLoadedRev.value = watchlistRevision.value
    }
    ElMessage.success(`已加入自选：${stock.name || stock.ts_code}`)
  } catch (e: any) {
    if (e?.response?.status === 409) {
      wlCodesReqId++
      const next = new Set(watchlistCodeSet.value)
      next.add(code)
      watchlistCodeSet.value = next
      ElMessage.info('该股票已在自选列表中')
    } else {
      ElMessage.error('加入自选失败: ' + userMessage(e, '请稍后重试'))
    }
  } finally {
    const rest = new Set(addingWatchlistCodes.value)
    rest.delete(code)
    addingWatchlistCodes.value = rest
    addingWatchlist.value = rest.size > 0
  }
}

let lastL1AccountId = ''
let lastL1Rev = -1

watch(currentAccountId, () => {
  l1ReqId++
  l1ReqAccId = ''
  l1ReqRev = -1
  l1HoldingsLoading.value = false
  l1HoldingsStatus.value = 'idle'
  l1LoadedAccountId.value = ''
  l1LoadedHoldingsRev.value = -1
  l1HoldingMap.value = {}
  l1HoldingCountMap.value = {}
  holdingCodeSet.value = new Set()
  if (!isRouteActive.value) return
  fetchL1Holdings()
})

const getL1HoldingPct = (l1: string): string => {
  if (!l1 || !l1HoldingMap.value[l1]) return ''
  return (l1HoldingMap.value[l1] * 100).toFixed(1) + '%'
}

const toggleIndustryFilter = (ind?: string) => {
  if (!ind) return
  selectedIndustry.value = selectedIndustry.value === ind ? '' : ind
}

const activePoolTab = ref('all')

const spAiContextKey = computed(() => {
  const accId = currentAccountId.value || ''
  return JSON.stringify({
    acc: accId,
    accRev: getAccountRevision(accId),
    wlRev: watchlistRevision.value,
    stratRev: strategyRevision.value,
    lastUpdate: lastUpdate.value,
    tab: activePoolTab.value,
    ind: selectedIndustry.value,
    risk: selectedRiskFilter.value,
    roe: minRoeFilter.value,
    kw: searchKeyword.value.trim(),
    sort: spSortState.value,
    n: filteredPool.value.length,
    sample: filteredPool.value.slice(0, 45).map((r: any) => {
      const code = String(r.ts_code || '').toUpperCase()
      const l1 = r.industry_l1 || r.tdx_l1 || ''
      return [
        code,
        l1,
        r.score ?? null,
        r.latest ?? null,
        r.rise_from_1y_low_pct ?? null,
        r.pb ?? null,
        r.pe ?? null,
        r.roe_ttm ?? null,
        r.risk_level || '',
        r.debt_ratio_pct ?? null,
        r.goodwill_intangibles_pct ?? null,
        r.controller_pledge_pct ?? r.pledge_ratio_pct ?? null,
        holdingCodeSet.value.has(code) ? 1 : 0,
        watchlistCodeSet.value.has(code) ? 1 : 0,
        accId && l1 ? (l1HoldingCountMap.value[l1] ?? 0) : null,
      ]
    }),
  })
})
const poolTabs = computed(() => [
  { key: 'all', label: '全部' },
  { key: 'top', label: '高分 ≥85' },
  { key: 'mid', label: `中分 ${minScoreLabel.value}-84` },
])

const industryOptions = computed(() => {
  const counts: Record<string, number> = {}
  tableData.value.forEach((r: any) => {
    const ind = r.tdx_l1 || r.industry
    if (ind) counts[ind] = (counts[ind] || 0) + 1
  })
  return Object.entries(counts)
    .map(([name, count]) => ({ name, count }))
    .sort((a, b) => b.count - a.count || a.name.localeCompare(b.name, 'zh-CN'))
})

const riskFilterCounts = computed<Record<RiskFilterKey, number>>(() => {
  const list = tableData.value
  return {
    all: list.length,
    low: list.filter(r => r.risk_level === 'low').length,
    no_high: list.filter(r => r.risk_level !== 'high').length,
    high: list.filter(r => r.risk_level === 'high').length,
  }
})

const hasActiveFilters = computed(() =>
  Boolean(
    searchKeyword.value.trim() ||
    selectedIndustry.value ||
    selectedRiskFilter.value !== 'all' ||
    minRoeFilter.value > 0
  )
)

const resetFilters = () => {
  searchKeyword.value = ''
  selectedIndustry.value = ''
  selectedRiskFilter.value = 'all'
  minRoeFilter.value = 0
}

const spTableRef = ref<any>(null)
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
} = useStickyTableHorizontalScroll(spTableRef, stickyScrollbarRef)

const filteredPool = computed(() => {
  let list = tableData.value
  const minScore = minScoreLabel.value
  if (activePoolTab.value === 'top') {
    list = list.filter(r => (r.score ?? 0) >= 85)
  } else if (activePoolTab.value === 'mid') {
    list = list.filter(r => (r.score ?? 0) >= minScore && (r.score ?? 0) < 85)
  }

  const kw = searchKeyword.value.trim().toLowerCase()
  if (kw) {
    list = list.filter(
      r =>
        String(r.ts_code || '').toLowerCase().includes(kw) ||
        String(r.name || '').toLowerCase().includes(kw) ||
        String(r.tdx_l1 || '').toLowerCase().includes(kw) ||
        String(r.industry || '').toLowerCase().includes(kw)
    )
  }

  if (selectedIndustry.value) {
    list = list.filter(r => (r.tdx_l1 || r.industry) === selectedIndustry.value)
  }

  if (selectedRiskFilter.value === 'low') {
    list = list.filter(r => r.risk_level === 'low')
  } else if (selectedRiskFilter.value === 'no_high') {
    list = list.filter(r => r.risk_level !== 'high')
  } else if (selectedRiskFilter.value === 'high') {
    list = list.filter(r => r.risk_level === 'high')
  }

  if (minRoeFilter.value > 0) {
    list = list.filter(r => {
      const exactRoe = r.roe_ttm_exact ?? r.roe_ttm
      return exactRoe != null && Number.isFinite(Number(exactRoe)) && Number(exactRoe) >= minRoeFilter.value
    })
  }

  if (spSortState.value) {
    const { prop, order } = spSortState.value
    const dir = order === 'ascending' ? 1 : -1
    const riskRankMap: Record<string, number> = { low: 1, medium: 2, high: 3 }
    const isStringProp = prop === 'ts_code' || prop === 'industry' || prop === 'name'
    return [...list].sort((a, b) => {
      const av = prop === 'risk_level' ? (riskRankMap[String(a?.risk_level || '')] ?? null) : a?.[prop]
      const bv = prop === 'risk_level' ? (riskRankMap[String(b?.risk_level || '')] ?? null) : b?.[prop]
      const aNull = av == null || av === '' || (!isStringProp && !Number.isFinite(Number(av)))
      const bNull = bv == null || bv === '' || (!isStringProp && !Number.isFinite(Number(bv)))
      if (aNull && bNull) return 0
      if (aNull) return 1
      if (bNull) return -1
      if (isStringProp) {
        return String(av).localeCompare(String(bv), 'zh-CN') * dir
      }
      return (Number(av) - Number(bv)) * dir
    })
  }

  return list
})

watch(() => filteredPool.value.length, () => {
  nextTick(() => syncTableScroll())
})

const poolTabCount = (key: string) => {
  const minScore = minScoreLabel.value
  if (key === 'top') return tableData.value.filter(r => (r.score ?? 0) >= 85).length
  if (key === 'mid') return tableData.value.filter(r => (r.score ?? 0) >= minScore && (r.score ?? 0) < 85).length
  return tableData.value.length
}

const formatDeductRatioLabel = (row: any, decimals = 0): string => {
  const exact = row?.deduct_profit_ratio_exact
  const pct = exact != null && Number.isFinite(Number(exact))
    ? Number(exact) * 100
    : Number(row?.deduct_profit_ratio_pct)
  if (!Number.isFinite(pct)) return '—'
  if (row?.deduct_profit_flag === 'low_ratio') {
    const rounded = Number(pct.toFixed(decimals))
    if (rounded >= 50) return '<50%'
  }
  return `${pct.toFixed(decimals)}%`
}

const formatDeductTooltip = (row: any): string => {
  const fmtYi = (val: any) => (val != null && Number.isFinite(Number(val)) ? `${(Number(val) / 1e8).toFixed(2)} 亿` : '—')
  const parts: string[] = []
  if (row?.deduct_profit_flag === 'loss') {
    parts.push(Number(row.deduct_profit_ttm) === 0 ? '扣非 PE_TTM：不适用（扣非 TTM 为 0）' : '扣非 PE_TTM：不适用（扣非 TTM 亏损）')
  } else if (row?.pe_deduct_ttm != null && Number.isFinite(Number(row.pe_deduct_ttm))) {
    parts.push(`扣非 PE_TTM：${Number(row.pe_deduct_ttm).toFixed(2)}`)
  } else {
    return '暂无扣非归母净利润(TTM)数据'
  }
  if (row?.deduct_profit_ttm != null) parts.push(`扣非 TTM：${fmtYi(row.deduct_profit_ttm)}`)
  if (row?.parent_profit_ttm != null) parts.push(`归母 TTM：${fmtYi(row.parent_profit_ttm)}`)
  if (row?.deduct_profit_ratio_pct != null) parts.push(`扣非/归母：${formatDeductRatioLabel(row, 1)}`)
  if (row?.deduct_period_end) parts.push(`报告期：${row.deduct_period_end}`)
  if (row?.deduct_profit_flag === 'loss') {
    parts.push('提示：扣非归母净利润 TTM ≤ 0，当前归母 PE 受非经常性损益影响')
  } else if (row?.deduct_profit_flag === 'low_ratio') {
    parts.push('提示：扣非/归母 < 50%，非经常性损益占比较高')
  }
  return parts.join('｜')
}

const getRowClass = ({ row }: { row: any }) => {
  if (row?.risk_level === 'high') return 'clickable-row row-risk-high'
  if ((row?.score ?? 0) >= 85) return 'clickable-row row-score-top'
  return 'clickable-row row-score-mid'
}

const fetchPool = async () => {
  loading.value = true
  try {
    const res = await stockPoolService.getPool()
    if (res.data.status === 'success') {
      tableData.value = res.data.data.map((r: any) => ({ ...r, _rt_change_pct: null }))
      if (tableData.value.length > 0) {
        lastUpdate.value = tableData.value[0].updated_at
      }
    }
  } catch (e) {
    console.error(e)
    ElMessage.error('获取优选池失败')
  } finally {
    loading.value = false
  }
}

const scanPool = async () => {
  scanning.value = true
  try {
    const res = await api.post('/api/analysis/stock-pool/scan', null, { timeout: 300000 })
    if (res.data.status === 'success') {
      ElMessage.success(`扫描完成，发现 ${res.data.count} 只优质标的`)
      await fetchPool()
    } else {
      ElMessage.warning(res.data.message)
    }
  } catch (e: any) {
    ElMessage.error('扫描失败: ' + userMessage(e, '请稍后重试'))
  } finally {
    scanning.value = false
  }
}

// 风险扫描状态：挂载/激活同步与定时轮询共用同一个在途请求；epoch 在启动扫描、离开页面时递增，
// 使上一轮或离开前发出的回包不能再修改当前状态。
let riskEpoch = 0
let riskStatusInFlight = false
let riskResyncPending = false
// 曾观察到扫描运行（含已被作废的回包）后，选股池数据可能落后于风险库，终态时需刷新
let riskPoolStale = false

const stopRiskScanPoller = () => {
  if (riskScanPoller) { clearInterval(riskScanPoller); riskScanPoller = null }
}

const startRiskScanPoller = () => {
  stopRiskScanPoller()
  if (pageActive) riskScanPoller = setInterval(() => { void refreshRiskScanStatus('poll') }, 3000)
}

const refreshRiskScanStatus = async (origin: 'poll' | 'sync') => {
  if (origin === 'poll' && !pageActive) {
    stopRiskScanPoller()
    return
  }
  if (riskStatusInFlight) {
    // 同步请求在有在途请求时排队，等在途请求结束后重新同步；轮询则等下一个周期
    if (origin === 'sync') riskResyncPending = true
    return
  }
  riskStatusInFlight = true
  const epoch = riskEpoch
  try {
    const res = await stockPoolService.getRiskScanStatus()
    if (res.data?.status === 'running') riskPoolStale = true
    if (epoch !== riskEpoch || (origin === 'poll' && !pageActive)) return
    const s = res.data
    riskScanProgress.value = s?.progress ?? 0
    riskScanTotal.value = s?.total ?? 0
    if (s?.status === 'running') {
      scanningRisk.value = true
      if (!riskScanPoller) startRiskScanPoller()
      return
    }
    const wasScanning = scanningRisk.value
    const needRefresh = wasScanning || riskPoolStale
    stopRiskScanPoller()
    scanningRisk.value = false
    if (s?.status === 'done' || s?.status === 'warning') {
      if (wasScanning) {
        if (s.status === 'done') ElMessage.success(s.message || '财务风险扫描完成')
        else ElMessage.warning(s.message || '财务风险扫描完成')
      }
      if (needRefresh) {
        riskPoolStale = false
        await fetchPool()
      }
    } else if (s?.status === 'error') {
      if (wasScanning) ElMessage.error('财务扫描失败: ' + (s.message || '未知错误'))
      riskPoolStale = false
    }
  } catch {
    if (epoch === riskEpoch && scanningRisk.value && pageActive && !riskScanPoller) startRiskScanPoller()
  } finally {
    riskStatusInFlight = false
    if (riskResyncPending) {
      riskResyncPending = false
      void refreshRiskScanStatus('sync')
    }
  }
}

const syncRiskScanStatus = () => refreshRiskScanStatus('sync')

const scanRisk = async (fullMarket = true) => {
  if (scanningRisk.value) return
  riskEpoch++
  riskPoolStale = true
  scanningRisk.value = true
  riskScanProgress.value = 0
  riskScanTotal.value    = 0

  try {
    const poolOnly = !fullMarket
    const res = await stockPoolService.scanRiskFlags('tdx', poolOnly)
    const status = res.data.status

    if (status === 'started') {
      ElMessage.info(res.data.message || '全市场风险扫描已启动，正在后台运行...')
      startRiskScanPoller()
    } else if (status === 'running') {
      ElMessage.info(res.data.message)
      startRiskScanPoller()
    } else if (status === 'success' || status === 'done' || status === 'warning') {
      scanningRisk.value = false
      if (status === 'warning') ElMessage.warning(res.data.message)
      else                      ElMessage.success(res.data.message)
      await fetchPool()
    } else {
      scanningRisk.value = false
      ElMessage.error('财务风险扫描失败: ' + (res.data.message || '未知错误'))
    }
  } catch (e: any) {
    scanningRisk.value = false
    ElMessage.error('财务风险扫描请求失败: ' + userMessage(e, '请稍后重试'))
  }
}

// 实时行情轮询（更新现价/涨跌幅与 1年/3年评分）
const pollQuotes = async () => {
  if (!tableData.value.length) return
  const codes = tableData.value.map(r => r.ts_code).filter(Boolean)
  try {
    const res = await quotesService.getQuotes(codes)
    quoteStatus.value = { is_a_trading: res.data?.is_a_trading, is_hk_trading: res.data?.is_hk_trading }
    if (res.data?.data) {
      const quotes = res.data.data
      tableData.value.forEach((h: any) => {
        const q = quotes[h.ts_code]
        if (q) {
          if (q.change_pct != null) h._rt_change_pct = q.change_pct
          const rtPrice = q.price ?? q.current_price
          if (rtPrice != null && rtPrice > 0) {
            h.latest = rtPrice
            const lat = h.latest
            if (h.low_252d > 0) {
              const rawRise1y = ((lat - h.low_252d) / h.low_252d) * 100
              h.rise_from_1y_low_pct = Math.round(rawRise1y * 100) / 100
              const ds1 = distScore(rawRise1y, lat, h.low_252d)
              h.dist_score = ds1
              const s1 = calcWeightedScore(h.pb_score, h.pe_score, ds1)
              if (s1 != null) h.score = s1
            }
            if (h.low_756d > 0) {
              const rawRise3y = ((lat - h.low_756d) / h.low_756d) * 100
              h.rise_from_3y_low_pct = Math.round(rawRise3y * 100) / 100
              const ds3 = distScore(rawRise3y, lat, h.low_756d)
              h.dist_score_3y = ds3
              const s3 = calcWeightedScore(h.pb_score, h.pe_score, ds3)
              if (s3 != null) h.score_3y = s3
            }
            if (h.low_all > 0) h.rise_from_all_low_pct = Math.round(((lat - h.low_all) / h.low_all) * 10000) / 100
          }
        }
      })
    }
  } catch {
    // 行情轮询失败不影响主功能
  }
}

const quotePolling = useSmartPolling({
  callback: pollQuotes,
  getIntervalMs: () => (quoteStatus.value?.is_a_trading || quoteStatus.value?.is_hk_trading ? 8000 : 60000),
})

const openDetail = (row: any) => {
  stopAnalysis()
  aiResult.value = ''
  aiError.value = ''
  selectedStock.value = row
  drawerVisible.value = true
}

watch(drawerVisible, (visible) => {
  if (!visible) stopAnalysis()
})

const openF10 = (tsCode: string) => {
  const code = tsCode.split('.')[0]
  window.open(`https://basic.10jqka.com.cn/${code}/`, '_blank', 'noopener,noreferrer')
}

const copyCode = (code: string) => {
  navigator.clipboard.writeText(code).then(() => {
    ElMessage.success('代码已复制: ' + code)
  })
}

const parseDecimalBigInt = (n: number): { int: bigint; scale: number } | null => {
  if (!Number.isFinite(n)) return null
  const s = String(n).trim().toLowerCase()
  const m = s.match(/^([+-]?)(\d+)(?:\.(\d+))?(?:e([+-]?\d+))?$/)
  if (!m) return null
  const sign = m[1] === '-' ? -1n : 1n
  const intPart = m[2]
  const fracPart = m[3] || ''
  const exp = m[4] ? parseInt(m[4], 10) : 0
  let digits = BigInt(intPart + fracPart) * sign
  let scale = fracPart.length - exp
  if (scale < 0) {
    digits *= 10n ** BigInt(-scale)
    scale = 0
  }
  return { int: digits, scale }
}

/** 精确十进制交叉相乘比较 (price - low) / low * 100 与 thrPct，消除 10.30/10.00 -> 3.000000000000007 浮点漂移 */
const compareRiseAgainstThreshold = (
  rise: number,
  thrPct: number,
  price?: number | null,
  low?: number | null,
): number => {
  if (
    price != null &&
    low != null &&
    Number.isFinite(Number(price)) &&
    Number.isFinite(Number(low)) &&
    Number(low) > 0 &&
    Number.isFinite(thrPct)
  ) {
    const dp = parseDecimalBigInt(Number(price))
    const dl = parseDecimalBigInt(Number(low))
    const dt = parseDecimalBigInt(thrPct)
    if (dp && dl && dt) {
      // Compare (price - low) * 100  vs  thrPct * low
      const commonPL = Math.max(dp.scale, dl.scale)
      const pScaled = dp.int * 10n ** BigInt(commonPL - dp.scale)
      const lScaled = dl.int * 10n ** BigInt(commonPL - dl.scale)
      const lhs = (pScaled - lScaled) * 100n * 10n ** BigInt(dt.scale)
      const rhs = dt.int * lScaled
      return lhs < rhs ? -1 : lhs > rhs ? 1 : 0
    }
  }
  return rise < thrPct ? -1 : rise > thrPct ? 1 : 0
}

const distScore = (rise: number | null, price?: number | null, low?: number | null): number | null => {
  if (rise == null || !Number.isFinite(Number(rise))) return null
  const val = Number(rise)
  const buckets = scoringConfig.value?.distance_buckets
  const direction = scoringConfig.value?.distance_direction || 'lower_better'
  if (buckets?.length) {
    let elseVal: number | null = null
    const rules: Array<{ thr: number; score: number }> = []
    for (const b of buckets) {
      if (b.else != null && Number.isFinite(Number(b.else))) {
        elseVal = Number(b.else)
        continue
      }
      const rawThr = direction === 'higher_better' ? (b.min ?? b.max) : (b.max ?? b.min)
      if (rawThr != null && b.score != null && Number.isFinite(Number(rawThr)) && Number.isFinite(Number(b.score))) {
        rules.push({ thr: Number(rawThr), score: Number(b.score) })
      }
    }
    if (direction === 'higher_better') {
      rules.sort((a, b) => b.thr - a.thr)
      for (const r of rules) {
        if (compareRiseAgainstThreshold(val, r.thr, price, low) >= 0) return r.score
      }
    } else {
      rules.sort((a, b) => a.thr - b.thr)
      for (const r of rules) {
        if (compareRiseAgainstThreshold(val, r.thr, price, low) <= 0) return r.score
      }
    }
    return elseVal
  }
  if (compareRiseAgainstThreshold(val, 3, price, low) <= 0)  return 100
  if (compareRiseAgainstThreshold(val, 6, price, low) <= 0)  return 90
  if (compareRiseAgainstThreshold(val, 10, price, low) <= 0) return 75
  if (compareRiseAgainstThreshold(val, 20, price, low) <= 0) return 50
  return 25
}

const pctSign = (val: unknown, digits = 2): -1 | 0 | 1 => {
  const n = Number(val)
  if (!Number.isFinite(n)) return 0
  const rounded = Number(n.toFixed(digits))
  if (Object.is(rounded, -0) || rounded === 0) return 0
  return rounded > 0 ? 1 : -1
}

const pctChangeClass = (val: unknown, digits = 2): string => {
  const s = pctSign(val, digits)
  if (s > 0) return 'chg-up'
  if (s < 0) return 'chg-dn'
  return 'chg-neu'
}

const formatArrowPct = (val: unknown, digits = 2): string => {
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  const s = pctSign(n, digits)
  if (s === 0) return `${(0).toFixed(digits)}%`
  return `${s > 0 ? '▲' : '▼'}${Math.abs(n).toFixed(digits)}%`
}

const formatSignedPct = (val: unknown, digits = 1): string => {
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  const s = pctSign(n, digits)
  if (s === 0) return `${(0).toFixed(digits)}%`
  return `${s > 0 ? '+' : ''}${n.toFixed(digits)}%`
}

const formatScore = (val: number | string | null | undefined): string => {
  const n = Number(val)
  if (!Number.isFinite(n)) return '—'
  return Number.isInteger(n) ? String(n) : n.toFixed(1)
}

const getScorePillClass = (score: number): string => {
  if (score >= 85) return 'score-pill--high'
  if (score >= 75) return 'score-pill--mid'
  return 'score-pill--low'
}

const getScoreColor = (score: number) => {
  if (score >= 90) return 'var(--success-color)'
  if (score >= 80) return 'var(--primary-color)'
  return 'var(--warning-color)'
}

const getSubScoreColor = (score: number | null) => {
  if (score == null) return 'var(--text-secondary)'
  if (score >= 90) return 'var(--success-color)'
  if (score >= 75) return 'var(--primary-color)'
  if (score >= 55) return 'var(--warning-color)'
  return 'var(--danger-color)'
}

// 全局 `/` 快捷键聚焦搜索框（对齐持仓分析）
const handleGlobalKeydown = (e: KeyboardEvent) => {
  if (!isRouteActive.value || e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return
  const tag = (e.target as HTMLElement | null)?.tagName
  if (tag === 'INPUT' || tag === 'TEXTAREA' || (e.target as HTMLElement | null)?.isContentEditable) return
  e.preventDefault()
  searchInputRef.value?.focus()
}

let poolLoaded = false
let pageActive = true

onMounted(async () => {
  headerSlotReady.value = !!document.getElementById('header-right-slot')
  window.addEventListener('keydown', handleGlobalKeydown)
  await accountStore.fetchAccounts()
  fetchScoringConfig()
  syncRiskScanStatus()
  fetchWatchlistCodes()
  await fetchPool()
  fetchMarketSignal()
  fetchL1Holdings()
  poolLoaded = true
  if (pageActive) quotePolling.start()
})

onActivated(() => {
  isRouteActive.value = true
  pageActive = true
  headerSlotReady.value = !!document.getElementById('header-right-slot')
  if (!poolLoaded) return
  const accId = currentAccountId.value || ''
  const curRev = getAccountRevision(accId)
  if (
    !(l1HoldingsStatus.value === 'loading' && l1ReqAccId === accId && l1ReqRev === curRev) &&
    (accId !== lastL1AccountId ||
      curRev !== lastL1Rev ||
      l1HoldingsStatus.value !== 'ready' ||
      l1LoadedAccountId.value !== accId ||
      l1LoadedHoldingsRev.value !== curRev)
  ) {
    fetchL1Holdings(accId === lastL1AccountId && curRev !== lastL1Rev)
  }
  syncRiskScanStatus()
  const curWlRev = watchlistRevision.value
  if (
    !(wlCodesStatus.value === 'loading' && wlCodesReqRev === curWlRev) &&
    (wlCodesStatus.value !== 'ready' || wlCodesLoadedRev.value !== curWlRev)
  ) {
    fetchWatchlistCodes()
  }
  quotePolling.start()
})

onDeactivated(() => {
  isRouteActive.value = false
  pageActive = false
  riskEpoch++
  quotePolling.stop()
  stopRiskScanPoller()
})

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleGlobalKeydown)
  stopRiskScanPoller()
  stopAnalysis()
})
</script>

<style scoped>
.stock-pool-page { padding: 0; }

/* ══════════════════════════════════════════
   TOP-BAR STATS — Teleport 注入 #header-right-slot
   ══════════════════════════════════════════ */
.sp-top-stats {
  display: flex;
  align-items: center;
  gap: 0;
}
.sp-top-stat {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  padding: 0 14px;
}
.sp-top-divider {
  width: 1px;
  height: 26px;
  background: rgba(255, 255, 255, 0.10);
  flex-shrink: 0;
}
[data-theme="light"] .sp-top-divider {
  background: rgba(0, 0, 0, 0.10);
}
.sp-top-label {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 10px;
  color: var(--text-muted);
  letter-spacing: 0.05em;
  line-height: 1.1;
  margin-bottom: 2px;
  white-space: nowrap;
}
.sp-top-value {
  font-size: 14.5px;
  font-weight: 700;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  color: var(--text-color);
  letter-spacing: -0.01em;
  line-height: 1.2;
  white-space: nowrap;
}
.sp-top-sub {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--success-color);
}
.signal-dot-inline {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}
.signal-dot-inline.signal-green  { background: var(--success-color); box-shadow: 0 0 6px rgba(48, 209, 88, 0.6); }
.signal-dot-inline.signal-yellow { background: var(--warning-color); box-shadow: 0 0 6px rgba(255, 159, 10, 0.6); }
.signal-dot-inline.signal-red    { background: var(--danger-color);  box-shadow: 0 0 6px rgba(255, 69, 58, 0.6); }
.signal-dot-inline.signal-gray   { background: var(--text-muted); }

/* ══════════════════════════════════════════
   TOPBAR — 单行顶部操作带（对齐持仓分析）
   ══════════════════════════════════════════ */
.sp-topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.sp-topbar-left,
.sp-topbar-right {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.sp-topbar-left {
  flex-wrap: wrap;
  row-gap: 8px;
}
.sp-topbar-divider {
  width: 1px;
  height: 22px;
  background: var(--border-color);
  flex-shrink: 0;
}

/* 轻量分段切换胶囊 */
.sp-mode-tabs {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 9px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.08);
  flex-shrink: 0;
}
.sp-mode-tab {
  padding: 4px 12px;
  border: none;
  border-radius: 7px;
  background: transparent;
  color: var(--text-muted);
  font-size: 12.5px;
  font-weight: 500;
  font-family: inherit;
  line-height: 1.5;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, color 0.15s ease;
}
.sp-mode-tab:hover { color: var(--text-color); }
.sp-mode-tab.is-active {
  background: rgba(37, 99, 235, 0.16);
  color: var(--primary-color);
  font-weight: 600;
}
.sp-tab-count {
  margin-left: 3px;
  font-size: 10.5px;
  opacity: 0.72;
  font-variant-numeric: tabular-nums;
}
[data-theme="light"] .sp-mode-tabs {
  background: rgba(0, 0, 0, 0.04);
  border-color: rgba(0, 0, 0, 0.08);
}
[data-theme="light"] .sp-mode-tab.is-active {
  background: #ffffff;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.08);
}

/* 搜索框（对齐持仓分析） */
.search-wrap {
  position: relative;
  display: flex;
  align-items: center;
}
.search-icon {
  position: absolute;
  left: 10px;
  width: 14px;
  height: 14px;
  color: var(--text-muted);
  pointer-events: none;
}
.search-input {
  padding: 5px 26px 5px 30px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid rgba(255, 255, 255, 0.08);
  color: var(--text-color);
  font-size: 12.5px;
  font-family: inherit;
  width: 168px;
  outline: none;
  transition: border-color 0.15s, background 0.15s;
}
[data-theme="light"] .search-input {
  background: rgba(0, 0, 0, 0.03);
  border-color: rgba(0, 0, 0, 0.10);
}
.search-input::placeholder { color: var(--text-muted); }
.search-input:focus {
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

.sp-industry-select { width: 124px; }

/* 快捷胶囊 & 视图切换 */
.quick-filter,
.view-mode-switch {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.08);
}
[data-theme="light"] .quick-filter,
[data-theme="light"] .view-mode-switch {
  background: rgba(0, 0, 0, 0.04);
  border-color: rgba(0, 0, 0, 0.08);
}
.qf-btn,
.view-mode-btn {
  padding: 4px 8px;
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
.qf-btn:hover,
.view-mode-btn:hover { color: var(--text-color); }
.qf-btn.is-active,
.view-mode-btn.is-active {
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

.basis-info-btn {
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid var(--border-color);
  background: transparent;
  color: var(--text-muted);
  font-size: 11.5px;
  cursor: pointer;
  transition: color 0.15s, border-color 0.15s;
}
.basis-info-btn:hover { color: var(--text-color); border-color: var(--text-secondary); }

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
.live-badge.active {
  background: rgba(48, 209, 88, 0.10);
  color: var(--success-color);
}
.live-dot {
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
  flex-shrink: 0;
}
.live-badge.active .live-dot { animation: pulse-dot 1.5s ease-in-out infinite; }
@keyframes pulse-dot {
  0%, 100% { opacity: 1; box-shadow: 0 0 0 0 rgba(48, 209, 88, 0.5); }
  50% { opacity: 0.7; box-shadow: 0 0 0 4px rgba(48, 209, 88, 0); }
}

/* 顶部操作按钮（对齐持仓分析 .action-bar） */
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
  border-color: transparent;
  box-shadow: 0 3px 10px var(--primary-glow, rgba(37, 99, 235, 0.3));
}
.action-btn--secondary {
  background: transparent;
  border-color: color-mix(in srgb, var(--text-secondary) 40%, transparent);
  color: var(--text-color);
}
.action-btn--secondary:hover:not(:disabled) {
  background: var(--card-bg-hover, rgba(128, 128, 128, 0.08));
  border-color: var(--text-secondary);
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
.sp-table-shell {
  position: relative;
  background: var(--card-bg);
  border: var(--glass-border);
  border-radius: 14px;
  box-shadow: var(--glass-shadow);
}
.sp-table { overflow: visible !important; }
.sp-table :deep(.el-table__inner-wrapper) { overflow: visible !important; }

.sp-table :deep(.el-table__header-wrapper) {
  position: sticky;
  top: calc(-1 * var(--layout-main-pad-top, 24px));
  z-index: 20;
  overflow: hidden;
  background: var(--card-bg);
  border-radius: 14px 14px 0 0;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.22);
}
[data-theme="light"] .sp-table :deep(.el-table__header-wrapper) {
  background: var(--card-bg);
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.06);
}

.sp-table :deep(.el-table__header th.el-table__cell) {
  padding: 9px 0 !important;
  border-right: 1px solid var(--border-color) !important;
  text-align: center !important;
}
.sp-table :deep(.el-table__header th.el-table__cell .cell) {
  white-space: nowrap;
  padding-left: 6px !important;
  padding-right: 6px !important;
  text-overflow: clip;
  text-align: center !important;
  justify-content: center;
}

.sp-table :deep(.el-table__body td.el-table__cell) {
  padding: 7px 0 !important;
  border-bottom-color: rgba(255, 255, 255, 0.04) !important;
}
[data-theme="light"] .sp-table :deep(.el-table__body td.el-table__cell) {
  border-bottom-color: rgba(15, 23, 42, 0.06) !important;
}
.sp-table :deep(.el-table__body td.el-table__cell .cell) {
  line-height: 19px;
  padding-left: 6px !important;
  padding-right: 6px !important;
}
.sp-table :deep(.el-table__body tr:last-child td.el-table__cell) { border-bottom: none !important; }
.sp-table :deep(.clickable-row) { cursor: pointer; }
.sp-table :deep(.el-table__body tr:hover td.el-table__cell) {
  background: rgba(255, 255, 255, 0.035) !important;
}
[data-theme="light"] .sp-table :deep(.el-table__body tr:hover td.el-table__cell) {
  background: rgba(15, 23, 42, 0.028) !important;
}

/* 左侧首格 2.5px 语义强调竖条（对齐持仓分析） */
.sp-table :deep(tr.row-score-top td.el-table__cell:first-child) {
  box-shadow: inset 2.5px 0 0 var(--success-color) !important;
}
.sp-table :deep(tr.row-score-mid td.el-table__cell:first-child) {
  box-shadow: inset 2.5px 0 0 var(--primary-color) !important;
}
.sp-table :deep(tr.row-risk-high td.el-table__cell:first-child) {
  box-shadow: inset 2.5px 0 0 var(--danger-color) !important;
}

/* 固定左列实底（防横向滚动透字） */
.sp-table :deep(th.el-table-fixed-column--left) {
  background: var(--card-bg) !important;
  z-index: 3 !important;
}
.sp-table :deep(td.el-table-fixed-column--left) {
  background: #131823;
  z-index: 2;
}
.sp-table :deep(.el-table__body tr:hover td.el-table-fixed-column--left) {
  background: #1b202a !important;
}
[data-theme="light"] .sp-table :deep(th.el-table-fixed-column--left) {
  background: var(--card-bg) !important;
}
[data-theme="light"] .sp-table :deep(td.el-table-fixed-column--left) {
  background: #ffffff;
}
[data-theme="light"] .sp-table :deep(.el-table__body tr:hover td.el-table-fixed-column--left) {
  background: #f8fafc !important;
}
.sp-table :deep(td.el-table-fixed-column--left)::after,
.sp-table :deep(th.el-table-fixed-column--left)::after {
  content: '';
  position: absolute;
  top: 0;
  bottom: 0;
  right: -8px;
  width: 8px;
  background: linear-gradient(to right, rgba(0, 0, 0, 0.22), rgba(0, 0, 0, 0));
  pointer-events: none;
}

/* ── 单元格排版 ── */
.cell-stock { display: flex; flex-direction: column; align-items: flex-start; text-align: left; gap: 1px; }
.stk-name-row { display: flex; align-items: center; justify-content: flex-start; gap: 4px; flex-wrap: nowrap; }
.stk-name { font-size: 13px; font-weight: 600; color: var(--text-color); white-space: nowrap; }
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
.badge-watch { color: var(--warning-color); background: rgba(255, 159, 10, 0.15); }

.cell-ind { display: flex; flex-direction: column; gap: 1px; width: 100%; }
.ind-top { display: flex; align-items: center; justify-content: space-between; gap: 5px; width: 100%; }
.ind-l1 { font-size: 12.5px; font-weight: 600; color: var(--text-color); min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ind-clickable { cursor: pointer; transition: color 0.15s; }
.ind-clickable:hover,
.ind-active { color: var(--primary-color); }
.ind-weight {
  margin-left: auto;
  flex-shrink: 0;
  font-size: 10px;
  font-weight: 600;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  color: var(--primary-color);
  background: rgba(37, 99, 235, 0.12);
  border-radius: 4px;
  padding: 0 4px;
}
.ind-l2 { font-size: 11px; color: var(--text-muted); }

/* 评分胶囊（对齐持仓分析与自选股） */
.score-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 36px;
  padding: 2px 6px;
  border-radius: 6px;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 12.5px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}
.score-pill--high { color: var(--success-color); background: rgba(5, 150, 105, 0.12); }
.score-pill--mid  { color: var(--primary-color); background: rgba(37, 99, 235, 0.12); }
.score-pill--low  { color: var(--warning-color); background: rgba(217, 119, 6, 0.12); }

/* 行内加入自选操作按钮（极简风格，对齐持仓分析） */
.row-watch-btn {
  padding: 2px 6px;
  border-radius: 5px;
  border: 1px solid rgba(37, 99, 235, 0.35);
  background: rgba(37, 99, 235, 0.08);
  color: var(--primary-color);
  font-size: 11.5px;
  font-weight: 600;
  font-family: inherit;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
}
.row-watch-btn:hover:not(:disabled) {
  background: var(--primary-color);
  border-color: var(--primary-color);
  color: #fff;
}
.row-watch-btn:disabled { opacity: 0.5; cursor: not-allowed; }
.row-watch-done {
  font-size: 11.5px;
  color: var(--text-muted);
  white-space: nowrap;
}

/* 数值列 */
.cell-num { display: flex; flex-direction: column; align-items: flex-end; gap: 1px; }
.num-main {
  font-size: 13px;
  font-weight: 600;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  color: var(--text-color);
}
.num-main-sm {
  font-size: 12.5px;
  font-weight: 600;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}
.num-sub {
  font-size: 11px;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}
.num-ref {
  font-size: 10px;
  color: var(--text-muted);
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}
.mono-val {
  font-size: 12px;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

/* 风险胶囊（对齐持仓分析扁平语义徽标） */
.risk-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 1px 7px;
  border-radius: 5px;
  font-size: 11px;
  font-weight: 700;
}
.risk-low    { color: var(--success-color); background: rgba(5, 150, 105, 0.12); }
.risk-medium { color: var(--warning-color); background: rgba(217, 119, 6, 0.13); }
.risk-high   { color: var(--danger-color);  background: rgba(220, 38, 38, 0.12); }

.deduct-tag {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0 5px;
  border-radius: 4px;
  font-size: 10px;
  font-weight: 700;
  line-height: 1.5;
  white-space: nowrap;
}
.deduct-loss { color: var(--danger-color); background: rgba(220, 38, 38, 0.12); }
.deduct-warn { color: var(--warning-color); background: rgba(217, 119, 6, 0.14); }
.val-warn { color: var(--warning-color); font-weight: 600; }
.sc-detail--sub { margin-top: 3px; display: flex; align-items: center; flex-wrap: wrap; gap: 3px; }

.chg-up  { color: var(--danger-color); }
.chg-dn  { color: var(--success-color); }
.chg-neu { color: var(--text-muted); }
.val-highlight { color: var(--primary-color); }
.val-danger { color: var(--danger-color); font-weight: 600; }
.val-ok { color: var(--success-color); }
.val-muted { color: var(--text-muted); }

/* ── 抽屉 ── */
.detail-header { display: flex; justify-content: space-between; align-items: flex-start; margin-bottom: 16px; }
.detail-meta { display: flex; flex-direction: column; gap: 3px; }
.detail-code { font-size: 13px; font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace; color: var(--text-secondary); }
.detail-industry { font-size: 12px; color: var(--text-muted); }
.detail-actions { display: flex; gap: 8px; }

.detail-summary {
  display: flex; align-items: center;
  background: var(--card-bg); border: 1px solid var(--border-color);
  border-radius: 10px; padding: 14px 16px;
  margin-bottom: 14px;
}
.summary-item { flex: 1; text-align: center; }
.summary-value { font-size: 20px; font-weight: 700; font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace; line-height: 1; }
.summary-label { font-size: 11px; color: var(--text-muted); margin-top: 4px; }
.summary-divider { width: 1px; height: 34px; background: var(--border-color); margin: 0 8px; }

.price-row {
  display: flex;
  background: var(--card-bg); border: 1px solid var(--border-color);
  border-radius: 10px; padding: 12px 16px;
  margin-bottom: 14px;
}
.pr-item { flex: 1; text-align: center; }
.pr-val { font-size: 16px; font-weight: 600; font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace; }
.pr-label { font-size: 10px; color: var(--text-muted); margin-top: 3px; }

.score-cards { display: flex; flex-direction: column; gap: 10px; margin-bottom: 14px; }
.score-card {
  background: var(--card-bg); border: 1px solid var(--border-color);
  border-radius: 10px; padding: 12px 14px;
}
.sc-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
.sc-label { font-size: 13px; color: var(--text-secondary); }
.sc-value { font-size: 18px; font-weight: 700; font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace; }
.sc-detail { font-size: 11px; color: var(--text-muted); margin-top: 5px; }

.risk-detail {
  background: var(--card-bg); border: 1px solid var(--border-color);
  border-radius: 10px; padding: 12px 14px;
}
.rd-title { font-size: 13px; font-weight: 600; color: var(--text-color); margin-bottom: 8px; }
.rd-row {
  display: flex; justify-content: space-between; align-items: center;
  padding: 5px 0; border-bottom: 1px solid var(--border-color); font-size: 13px;
}
.rd-row:last-child { border-bottom: none; }
.rd-label { color: var(--text-secondary); }
.rd-flag { font-size: 11px; margin-left: 4px; }

.ai-result {
  white-space: pre-wrap;
  word-break: break-word;
  font-family: inherit;
  font-size: 13px;
  line-height: 1.7;
  color: var(--text-color);
  background: var(--bg-secondary, rgba(128, 128, 128, 0.08));
  border-radius: 8px;
  padding: 10px 12px;
  margin: 0;
  max-height: 420px;
  overflow-y: auto;
}

:deep(.stock-detail-drawer .el-drawer__title) { font-size: 16px; font-weight: 700; color: var(--text-color); }
:deep(.stock-detail-drawer .el-drawer__body) { padding: 18px; overflow-y: auto; }
.cell-stock--clickable { cursor: pointer; }
.cell-stock--clickable:hover .stk-name { color: var(--primary-color); text-decoration: underline; }
</style>
