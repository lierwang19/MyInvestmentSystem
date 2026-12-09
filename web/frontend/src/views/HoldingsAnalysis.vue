<template>
  <div class="holdings-analysis">

    <!-- ── 顶栏右上角资产指标：Teleport 注入 App.vue 的 #header-right-slot ── -->
    <Teleport to="#header-right-slot" v-if="headerSlotReady && isRouteActive && currentAccountId && analysisData">
      <div class="ha-top-stats">
        <div class="ha-top-stat">
          <span class="ha-top-label">总市值</span>
          <span class="ha-top-value">¥ {{ fmtBig(totalMarketValue) }}</span>
        </div>
        <span class="ha-top-divider"></span>
        <div class="ha-top-stat">
          <span class="ha-top-label">总资产</span>
          <span class="ha-top-value">¥ {{ fmtBig(analysisData.total_assets) }}</span>
        </div>
        <template v-if="Number(analysisData.reserve_cash || 0) > 0">
          <span class="ha-top-divider"></span>
          <div class="ha-top-stat" :title="`账面总资产 ¥${fmtBig(analysisData.total_assets)} + 场外备用金 ¥${fmtBig(analysisData.reserve_cash)}`">
            <span class="ha-top-label">计仓资金</span>
            <span class="ha-top-value">¥ {{ fmtBig(analysisData.effective_total_assets) }}</span>
          </div>
        </template>
        <span class="ha-top-divider"></span>
        <div class="ha-top-stat" :title="Number(analysisData.reserve_cash || 0) > 0 ? '按计仓总资金（含场外备用金）计算仓位' : '按账户总资产计算仓位'">
          <span class="ha-top-label">仓位</span>
          <span class="ha-top-value">{{ positionRatio === '—' ? '—' : positionRatio + '%' }}</span>
        </div>
      </div>
    </Teleport>

    <!-- ── NO ACCOUNT ── -->
    <div v-if="!currentAccountId" class="empty-tip">
      <el-alert :title="$t('holdings.selectAccount')" type="warning" show-icon />
    </div>

    <div v-else>
      <!-- ── 单行顶部操作带：模式切换 + 筛选 | 行情状态 + 交易操作 ── -->
      <div class="ha-topbar">
        <div class="ha-topbar-left">
          <!-- 轻量分段切换器（替代 el-tabs 头部；activeTab 及所有 watch/逻辑不变） -->
          <div class="ha-mode-tabs" role="tablist" aria-label="分析视图切换">
            <button type="button" role="tab" class="ha-mode-tab"
              :class="{ 'is-active': activeTab === 'holdings' }" :aria-selected="activeTab === 'holdings'"
              @click="activeTab = 'holdings'">持仓明细</button>
            <button type="button" role="tab" class="ha-mode-tab"
              :class="{ 'is-active': activeTab === 'dividends' }" :aria-selected="activeTab === 'dividends'"
              @click="activeTab = 'dividends'">分红分析</button>
          </div>
          <template v-if="activeTab === 'holdings'">
            <span class="ha-topbar-divider"></span>
            <div class="search-wrap">
              <svg class="search-icon" viewBox="0 0 16 16" fill="none">
                <circle cx="6.5" cy="6.5" r="4.5" stroke="currentColor" stroke-width="1.3"/>
                <path d="M10 10l3.5 3.5" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/>
              </svg>
              <input
                ref="searchInputRef"
                v-model="holdingsSearch"
                class="search-input"
                placeholder="代码 / 名称 / 拼音首字母…"
              />
              <!-- 极淡 `/` 键帽提示：全局按 / 可直达搜索框；输入有内容时隐藏 -->
              <kbd v-if="!holdingsSearch" class="search-kbd" aria-hidden="true">/</kbd>
            </div>
            <span v-if="holdingsSearch || industryL1Filter || quickFilter !== 'all'" class="result-count">
              {{ filteredHoldings.length }} / {{ analysisData?.holdings?.length ?? 0 }} 只
            </span>
            <el-tag
              v-if="industryL1Filter"
              size="small"
              type="warning"
              effect="plain"
              closable
              @close="industryL1Filter = ''"
              style="cursor: default;"
            >{{ industryL1Filter }}</el-tag>
            <!-- 低价口径说明：紧凑 ⓘ 图标按钮 + tooltip 保留完整口径文字（替代原整行横幅） -->
            <el-tooltip
              v-if="analysisData?.holdings?.length"
              :content="lowPriceBasisNote"
              placement="bottom"
              effect="light"
              popper-class="basis-tip-popper"
            >
              <button type="button" class="basis-info-btn" aria-label="低价口径说明">ⓘ 口径</button>
            </el-tooltip>
            <!-- 核心/完整视图切换：核心视图隐藏 5 个次级明细列，偏好持久化到 localStorage -->
            <div class="view-mode-switch" role="group" aria-label="表格视图切换">
              <button type="button" class="view-mode-btn" :class="{ 'is-active': viewMode === 'core' }" @click="setViewMode('core')">核心视图</button>
              <button type="button" class="view-mode-btn" :class="{ 'is-active': viewMode === 'full' }" @click="setViewMode('full')">完整视图</button>
            </div>
            <!-- 快捷决策筛选：1 秒筛出今日行动清单，与搜索框、行业筛选叠加生效 -->
            <div class="quick-filter" role="group" aria-label="快捷决策筛选">
              <button
                v-for="opt in QUICK_FILTER_OPTIONS"
                :key="opt.key"
                type="button"
                class="qf-btn"
                :class="{ 'is-active': quickFilter === opt.key }"
                @click="quickFilter = opt.key"
              >{{ opt.label }}<span v-if="opt.key !== 'all' && quickFilterCounts[opt.key] > 0" class="qf-count">{{ quickFilterCounts[opt.key] }}</span></button>
            </div>
          </template>
        </div>
        <div class="ha-topbar-right">
          <!-- 紧凑行情状态徽标 -->
          <span class="live-badge" :class="{ active: (hasAHoldings && quoteStatus?.is_a_trading) || (hasHKHoldings && quoteStatus?.is_hk_trading) }">
            <span class="live-dot"></span>
            <template v-if="(hasAHoldings && quoteStatus?.is_a_trading) && (hasHKHoldings && quoteStatus?.is_hk_trading)">盘中实时</template>
            <template v-else-if="hasAHoldings && quoteStatus?.is_a_trading">A股盘中</template>
            <template v-else-if="hasHKHoldings && quoteStatus?.is_hk_trading">港股盘中</template>
            <template v-else>非交易时段</template>
            <span v-if="quoteStatus?.last_fetch" class="live-time">{{ quoteStatus.last_fetch }}</span>
          </span>
          <!-- 交易操作区：保留只读最近记录徽标，统一跳转到「账单录入」入口 -->
          <div class="action-bar">
            <el-tooltip
              v-if="hasLoadedAnalysis"
              :content="latestRecordTooltip"
              placement="bottom"
              effect="light"
            >
              <span class="latest-record-badge" :class="{ 'is-empty': !latestTransaction?.date }">
                <span class="latest-record-badge__label">最近记录</span>
                <span class="latest-record-badge__date">{{ latestTransaction?.date || '暂无' }}</span>
              </span>
            </el-tooltip>
            <button
              type="button"
              class="action-btn action-btn--entry"
              @click="goToImportFlow"
            >去账单录入</button>
          </div>
        </div>
      </div>

      <!-- ══ 内容区：持仓明细 ══ -->
      <template v-if="activeTab === 'holdings'">
          <p v-if="analysisData?.holdings?.length" class="mobile-table-hint">表格可左右滑动，查看更多数据和操作</p>

          <!-- 首次加载（尚无任何数据）：轻量骨架屏占位，避免大面积转圈/遮罩闪烁 -->
          <div v-if="loading && !analysisData" class="loading-area">
            <el-skeleton :rows="8" animated />
          </div>

          <template v-else>
          <!-- 已有数据时切账户：保留表格，仅显示轻量文字提示 -->
          <p v-if="loading && analysisData" class="refresh-hint">数据更新中…</p>
          <!-- ── HOLDINGS TABLE ── -->
          <div v-if="analysisData?.holdings?.length" class="holdings-table-shell" @wheel="handleTableWheel">
            <el-table
              ref="holdingsTableRef"
              :data="filteredHoldings"
              class="holdings-table"
              :row-class-name="getRowClass"
              :default-sort="{ prop: 'industry_l1_actual', order: 'descending' }"
              @sort-change="handleSortChange"
              @header-dragend="syncTableScroll"
              @row-click="handleRowClick"
              border
            >
              <!-- STOCK（fixed left：横向滚动时股票代码/名称始终可见） -->
              <el-table-column label="股票" width="128" fixed="left" sortable="custom" prop="ts_code">
                <template #default="{ row }">
                  <div class="cell-stock">
                    <span class="stk-name stk-clickable" title="点击查看股票明细与K线" @click.stop="openRowDetail(row)">{{ row.name }}</span>
                    <span class="stk-code">{{ row.ts_code?.replace(/\.[A-Z]+$/, '') }}</span>
                  </div>
                </template>
              </el-table-column>

              <!-- INDUSTRY -->
              <el-table-column label="行业" min-width="148" sortable="custom" prop="industry_l1_actual">
                <template #default="{ row }">
                  <div class="cell-ind">
                    <div class="ind-top">
                      <span
                        class="ind-l1"
                        :class="[
                          getIndustryTierClass(row),
                          { 'ind-clickable': !!row.industry_l1, 'ind-active': !!row.industry_l1 && row.industry_l1 === industryL1Filter }
                        ]"
                        :title="getIndustryTierTitle(row)"
                        @click.stop="toggleIndustryFilter(row)"
                      >{{ row.industry_l1 || '—' }}</span>
                      <span
                        class="ind-weight"
                        :class="getIndustryTierClass(row)"
                        :title="getIndustryTierTitle(row)"
                      >
                        {{ (row.industry_l1_actual * 100).toFixed(1) }}%
                      </span>
                    </div>
                    <div class="ind-bot">
                      <span class="ind-l2">{{ row.industry || '—' }}</span>
                      <span class="ind-weight-l2" :class="getInddiffClass(row)">
                        {{ (row.industry_actual * 100).toFixed(1) }}%
                      </span>
                    </div>
                  </div>
                </template>
              </el-table-column>

              <!-- WEIGHT -->
              <el-table-column label="个股权重" min-width="96" sortable prop="actual_weight" align="right">
                <template #default="{ row }">
                  <div class="cell-weight">
                    <span class="w-actual" :class="getWeightDiffClass(row)">
                      {{ (row.actual_weight * 100).toFixed(2) }}%
                    </span>
                    <span class="w-target">目标 {{ row.valuation_actionable === false ? '—' : (row.target_weight * 100).toFixed(2) + '%' }}</span>
                  </div>
                </template>
              </el-table-column>

              <!-- PRICE / CHANGE -->
              <el-table-column label="现价/涨跌" min-width="96" sortable="custom" prop="_rt_change_pct" align="right">
                <template #default="{ row }">
                  <div class="cell-price">
                    <span class="p-val">{{ row.price || '—' }}</span>
                    <span v-if="row.price_source !== 'realtime' && row.price_date" class="w-target" title="实时价暂缺，使用最近收盘价">收盘兜底 {{ row.price_date }}</span>
                    <span v-if="row._rt_change_pct != null"
                          class="p-chg"
                          :class="row._rt_change_pct > 0 ? 'chg-up' : row._rt_change_pct < 0 ? 'chg-dn' : 'chg-neu'">
                      {{ row._rt_change_pct >= 0 ? '▲' : '▼' }}{{ Math.abs(row._rt_change_pct).toFixed(2) }}%
                    </span>
                  </div>
                </template>
              </el-table-column>

              <!-- RISE FROM 1Y LOW -->
              <el-table-column label="涨幅1" min-width="92" sortable="custom" prop="yearly_growth" align="right">
                <template #default="{ row }">
                  <div class="cell-rise" title="相对低点上涨幅度＝（现价－复权低点）÷低点绝对值×100%，非投资收益率">
                    <span v-if="row.yearly_growth != null && !isNaN(row.yearly_growth)"
                          class="rise-pct"
                          :class="getRiseClass(row.yearly_growth)">
                      {{ row.yearly_growth > 0 ? '+' : '' }}{{ row.yearly_growth?.toFixed(1) }}%
                    </span>
                    <span v-else class="text-muted" :title="row.reference_errors?.low_252d || lowUnavailableReason(row.low_252d)">—</span>
                    <span v-if="row.low_252d != null && Number.isFinite(row.low_252d)" class="rise-ref">¥{{ row.low_252d?.toFixed(2) }}</span>
                  </div>
                </template>
              </el-table-column>

              <!-- RISE FROM 3Y LOW（核心视图隐藏） -->
              <el-table-column v-if="viewMode === 'full'" label="涨幅3" min-width="92" sortable="custom" prop="rise_from_3y_low_pct" align="right">
                <template #default="{ row }">
                  <div class="cell-rise" title="相对低点上涨幅度＝（现价－复权低点）÷低点绝对值×100%，非投资收益率">
                    <span v-if="row.rise_from_3y_low_pct != null && !isNaN(row.rise_from_3y_low_pct)"
                          class="rise-pct"
                          :class="getRiseClass(row.rise_from_3y_low_pct)">
                      {{ row.rise_from_3y_low_pct > 0 ? '+' : '' }}{{ row.rise_from_3y_low_pct?.toFixed(1) }}%
                    </span>
                    <span v-else class="text-muted" :title="row.reference_errors?.low_756d || lowUnavailableReason(row.low_756d)">—</span>
                    <span v-if="row.low_756d != null && Number.isFinite(row.low_756d)" class="rise-ref">¥{{ row.low_756d?.toFixed(2) }}</span>
                  </div>
                </template>
              </el-table-column>

              <!-- RISE FROM ALL-TIME LOW -->
              <el-table-column label="涨幅最低" min-width="92" sortable="custom" prop="rise_from_all_low_pct" align="right">
                <template #default="{ row }">
                  <div class="cell-rise" title="相对低点上涨幅度＝（现价－复权低点）÷低点绝对值×100%，非投资收益率">
                    <span v-if="row.rise_from_all_low_pct != null && !isNaN(row.rise_from_all_low_pct)"
                          class="rise-pct"
                          :class="getRiseClass(row.rise_from_all_low_pct)">
                      {{ row.rise_from_all_low_pct > 0 ? '+' : '' }}{{ row.rise_from_all_low_pct?.toFixed(1) }}%
                    </span>
                    <span v-else class="text-muted" :title="row.reference_errors?.low_all || lowUnavailableReason(row.low_all)">—</span>
                    <span v-if="row.low_all != null && Number.isFinite(row.low_all)" class="rise-ref">¥{{ row.low_all?.toFixed(2) }}</span>
                  </div>
                </template>
              </el-table-column>

              <!-- P&L -->
              <el-table-column label="盈亏" min-width="110" sortable prop="profit" align="right">
                <template #default="{ row }">
                  <div class="cell-pnl">
                    <span class="pnl-amt" :class="row.profit >= 0 ? 'pnl-pos' : 'pnl-neg'">
                      {{ row.profit >= 0 ? '+' : '' }}{{ row.profit?.toLocaleString('zh-CN', { maximumFractionDigits: 0 }) }}
                    </span>
                    <span v-if="!row.cost_recovered" class="pnl-pct" :class="row.profit_pct >= 0 ? 'pnl-pos' : 'pnl-neg'">
                      {{ row.profit_pct?.toFixed(2) }}%
                    </span>
                  </div>
                </template>
              </el-table-column>

              <!-- MARKET VALUE（核心视图隐藏） -->
              <el-table-column v-if="viewMode === 'full'" label="市值" min-width="90" sortable prop="market_value" align="right">
                <template #default="{ row }">
                  <span class="mono-num">{{ row.market_value ? row.market_value.toLocaleString('zh-CN', { maximumFractionDigits: 0 }) : '—' }}</span>
                </template>
              </el-table-column>

              <!-- QUANTITY（核心视图隐藏） -->
              <el-table-column v-if="viewMode === 'full'" label="数量" min-width="72" sortable prop="quantity" align="right">
                <template #default="{ row }">
                  <span class="mono-num">{{ row.quantity?.toLocaleString('zh-CN') ?? '—' }}</span>
                </template>
              </el-table-column>

              <!-- COST（核心视图隐藏） -->
              <el-table-column v-if="viewMode === 'full'" label="成本" min-width="84" sortable prop="cost" align="right">
                <template #default="{ row }">
                  <span class="mono-num">{{ typeof row.cost === 'number' ? row.cost.toFixed(3) : '—' }}</span>
                </template>
              </el-table-column>

              <!-- PB -->
              <el-table-column label="PB" min-width="64" sortable prop="pb" align="right">
                <template #default="{ row }">
                  <span v-if="row.pb" class="mono-num" :title="row.pb_source === 'tdx_financial_current' ? `报告期 ${row.pb_period_end}；披露日期 ${row.pb_announce_date}；每股净资产 ${row.pb_bvps} 元${row.pb_adjustments?.length ? '（已调整披露后分红送配）' : ''}` : row.pb_source === 'est' ? '估算值' : ''">
                    {{ row.pb_source === 'est' ? '~' : '' }}{{ row.pb }}
                  </span>
                  <span v-else class="text-muted" :title="row.pb_warning === 'independent_pb_basis_mismatch' ? '每股净资产口径存在差异，暂不提供 PB 和配置额度' : row.pb_warning ? '已披露的有效每股净资产暂不可用' : ''">—</span>
                </template>
              </el-table-column>

              <!-- PE_TTM：表头用简洁「PE」，tooltip 注明完整口径，保证表头单行不折行 -->
              <el-table-column label="PE" min-width="78" sortable prop="pe" align="right">
                <template #header>
                  <span title="PE_TTM 滚动市盈率">PE</span>
                </template>
                <template #default="{ row }">
                  <span
                    v-if="row.pe != null"
                    class="mono-num"
                    :title="row.pe < 0 ? 'PE_TTM 为负（TTM归母净利润亏损），PE分项计0分、PE胜算计50%' : 'PE_TTM：滚动12个月归母净利润口径'"
                  >
                    {{ Number(row.pe).toFixed(1) }}
                  </span>
                  <span v-else-if="row.pe_is_loss" class="pe-loss-tag" title="TTM归母净利润为负（亏损），PE分项计0分、PE胜算计50%">亏损</span>
                  <span v-else class="text-muted">—</span>
                </template>
              </el-table-column>

              <!-- ROE_TTM：净资产收益率（PB / PE_TTM × 100%） -->
              <el-table-column
                label="ROE"
                min-width="76"
                sortable="custom"
                prop="roe_ttm"
                align="right"
              >
                <template #header>
                  <span title="ROE_TTM（%）= PB / PE_TTM × 100，反映净资产造血能力（≥12% 优 / 8~12% 达标 / <8% 偏低）">ROE</span>
                </template>
                <template #default="{ row }">
                  <span
                    v-if="row.roe_ttm != null"
                    class="mono-num"
                    :style="{
                      color: row.roe_ttm >= 12 ? '#16a34a' : row.roe_ttm < 8 ? '#94a3b8' : '',
                      fontWeight: row.roe_ttm >= 12 ? 600 : 400,
                    }"
                    :title="`ROE_TTM = ${Number(row.roe_ttm).toFixed(1)}%（归母净利润TTM / 归母净资产）`"
                  >{{ Number(row.roe_ttm).toFixed(1) }}%</span>
                  <span v-else class="text-muted">—</span>
                </template>
              </el-table-column>

              <!-- SCORE RING -->
              <el-table-column label="评分" min-width="76" sortable prop="score" align="center">
                <template #default="{ row }">
                  <span
                    v-if="row.score != null"
                    class="score-pill"
                    :class="getScoreClass(row.score)"
                    title="三好学生综合分：PB×40% + PE×40% + 距1年低点×20%，与大数优选池同口径；亏损股 PE 分项计 0 分（满分 60）"
                  >{{ Number(row.score).toFixed(0) }}</span>
                  <span v-else class="text-muted">—</span>
                </template>
              </el-table-column>

              <!-- WIN PROB -->
              <el-table-column label="胜算" min-width="88" sortable prop="win_prob" align="center">
                <template #default="{ row }">
                  <div v-if="row.win_prob != null" class="cell-prob" :title="probTooltip(row)">
                    <div class="prob-track">
                      <div class="prob-fill"
                           :style="{ width: (row.win_prob * 100) + '%', background: getProbColor(row.win_prob) }">
                      </div>
                    </div>
                    <span class="prob-pct">{{ Math.round(row.win_prob * 100) }}%</span>
                  </div>
                  <span v-else class="text-muted">—</span>
                </template>
              </el-table-column>

              <!-- SUGGESTION -->
              <el-table-column label="建议" min-width="84" sortable prop="suggestion" align="center">
                <template #default="{ row }">
                  <span
                    class="pill"
                    :class="'pill-' + (row.suggestion?.toLowerCase().startsWith('sell') ? 'sell' : (row.suggestion || 'hold').toLowerCase())"
                    :title="row.suggestion_reason || ''"
                  >
                    {{ row.suggestion || '—' }}
                  </span>
                </template>
              </el-table-column>

              <!-- RISK（核心视图隐藏，点击弹出评分计算细则与风险详情） -->
              <el-table-column v-if="viewMode === 'full'" label="风险" min-width="72" align="center" sortable prop="risk_level">
                <template #default="{ row }">
                  <button
                    v-if="row.risk_level"
                    type="button"
                    class="risk-badge risk-badge--clickable"
                    :class="row.risk_level === 'high' ? 'risk-high' : row.risk_level === 'medium' ? 'risk-medium' : 'risk-low'"
                    title="点击查看评分计算细则与风险详情"
                    @click.stop="openRowRiskDetail(row)"
                  >
                    {{ row.risk_level === 'high' ? '高' : row.risk_level === 'medium' ? '中' : '低' }}
                  </button>
                  <button
                    v-else
                    type="button"
                    class="risk-empty-btn"
                    title="点击查看评分计算细则与风险情况"
                    @click.stop="openRowRiskDetail(row)"
                  >—</button>
                </template>
              </el-table-column>

              <!-- ACTIONS -->
              <el-table-column label="操作" min-width="148" align="center">
                <template #default="{ row }">
                  <div class="row-action-group">
                    <button class="row-action-btn row-action-btn--detail" @click="openRowDetail(row)">明细</button>
                    <button class="row-action-btn row-action-btn--edit" @click="openRowEditCost(row)">编辑</button>
                    <el-tooltip v-if="row.quantity === 0" content="将已清仓股票移入归档" placement="top">
                      <button class="row-action-btn row-action-btn--archive" @click="openRowArchive(row)">归档</button>
                    </el-tooltip>
                    <button class="row-action-btn row-action-btn--danger" @click="openRowDelete(row)">删除</button>
                  </div>
                </template>
              </el-table-column>

            </el-table>

            <!-- 轻盈汇总小计栏：紧贴表格末行、位于吸底水平滚动条上方，随当前筛选实时重算 -->
            <div class="table-summary-bar" aria-label="当前视图持仓汇总">
              <span class="ts-item">{{ isFiltered ? `筛选 ${summaryStats.count} / 总计 ${analysisData?.holdings?.length ?? 0} 只` : `当前 ${summaryStats.count} 只` }}</span>
              <span class="ts-sep"></span>
              <span class="ts-item">合计市值 <span class="ts-num">¥{{ fmtBig(summaryStats.mv) }}</span><span v-if="summaryMvPct !== null" class="ts-sub">(占总资产 {{ summaryMvPct }}%)</span></span>
              <span class="ts-sep"></span>
              <span class="ts-item">合计盈亏 <span class="ts-num" :class="summaryStats.pnl >= 0 ? 'text-red' : 'text-green'">{{ summaryStats.pnl >= 0 ? '+' : '-' }}¥{{ Math.abs(summaryStats.pnl).toLocaleString('zh-CN', { maximumFractionDigits: 0 }) }}</span></span>
            </div>

            <!-- 吸底水平滚动条：表格横向溢出时钉在视口底部，免去滚到几千像素高的表底 -->
            <div v-show="hasHorizontalOverflow" class="sticky-x-scrollbar" role="region" aria-label="持仓明细水平滚动条">
              <button type="button" class="sticky-x-arrow" :disabled="tableScrollLeft <= 1" aria-label="向左滑动" @click="scrollTableHorizontally(-320)">‹</button>
              <div ref="stickyScrollbarRef" class="sticky-x-track" @scroll="onStickyScroll">
                <div class="sticky-x-spacer" :style="{ width: spacerWidth + 'px' }"></div>
              </div>
              <button type="button" class="sticky-x-arrow" :disabled="tableScrollLeft >= tableMaxScrollLeft - 1" aria-label="向右滑动" @click="scrollTableHorizontally(320)">›</button>
            </div>
          </div>

          <EmptyState
            v-else
            title="暂无持仓数据"
            desc="请前往「账户数据 → 账单录入」导入券商账单、截图或手工记一笔"
            action-label="去账单录入"
            @action="goToImportFlow"
          />
          </template>
      </template>
      <!-- ══ 内容区：分红分析 ══ -->
      <DividendTab v-else-if="activeTab === 'dividends'" :account-id="currentAccountId" :active="activeTab === 'dividends'" />
    </div>

    <!-- ── DIALOGS ── -->
    <!-- Row-click dialogs (existing, keep compatibility) -->
    <TradeDialog
      v-model:visible="tradeDialogVisible"
      :stock="tradeStock"
      :type="tradeType"
      :analysis-data="analysisData"
      @success="handleTradeSuccess"
    />
    <EditCostDialog v-model:visible="editCostVisible" :stock="editCostStock" @success="onDialogSuccess" />
    <StockWorkspaceDrawer
      v-model:visible="detailVisible"
      context="holdings"
      :stock="detailStock"
      :stock-list="filteredHoldings"
      @select-stock="(row) => { detailStock = row }"
      @trade-success="onTransactionChanged"
    />
    <StockRiskScoreDrawer
      v-model:visible="riskDetailVisible"
      :stock="riskDetailStock"
      :price="riskDetailStock?.price ?? null"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, nextTick, onMounted, onUnmounted, onActivated, onDeactivated, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'

defineOptions({ name: 'HoldingsAnalysis' })
import { pinyin } from 'pinyin-pro'
import api from '../api'
import { holdingsService, notifyHoldingsChanged, getAccountRevision } from '../services/holdings'
import { quotesService } from '../services/quotes'
import { riseFromLow, lowUnavailableReason, orderSnapshotHoldings } from '../utils/holdingMetrics'
import { useAccountStore } from '../stores/account'
import { storeToRefs } from 'pinia'
import { ElMessage, ElMessageBox } from 'element-plus'

import TradeDialog from '../components/TradeDialog.vue'
import EditCostDialog from '../components/EditCostDialog.vue'
import StockWorkspaceDrawer from '../components/StockWorkspaceDrawer.vue'
import StockRiskScoreDrawer from '../components/StockRiskScoreDrawer.vue'
import { isDelistedStock } from '../utils/stockStatus'
import DividendTab from '../components/DividendTab.vue'
import EmptyState from '../components/EmptyState.vue'
import { useStickyTableHorizontalScroll } from '../composables/useStickyTableHorizontalScroll'
import { useSmartPolling } from '../composables/useSmartPolling'

const store = useAccountStore()
const { currentAccountId } = storeToRefs(store)

const activeTab = ref('holdings')
const loading = ref(false)
const analysisData = ref<any>(null)
const quoteStatus = ref<any>(null)
interface LatestTransactionMeta {
  date: string
  trans_type?: string
  ts_code?: string
  name?: string
}
const latestTransaction = ref<LatestTransactionMeta | null>(null)
const hasLoadedAnalysis = ref(false)

const TRANS_TYPE_LABELS: Record<string, string> = {
  BUY: '买入',
  SELL: '卖出',
  DIVIDEND: '分红',
  SPLIT: '送股',
  RIGHTS: '配股',
  DIVIDEND_TAX: '扣税',
  TRANSFER_OUT: '转出',
}

const latestRecordTooltip = computed(() => {
  const tx = latestTransaction.value
  if (!tx?.date) return '当前账户暂无交易录入记录'
  const action = TRANS_TYPE_LABELS[tx.trans_type || ''] || tx.trans_type || ''
  const target = [tx.name, tx.ts_code].filter(Boolean).join(' ')
  const detail = [action, target].filter(Boolean).join(' ')
  return detail ? `最近一笔录入：${tx.date} ${detail}` : `最近一笔录入日期：${tx.date}`
})

const extractLatestTransaction = (payload: any): LatestTransactionMeta | null => {
  if (payload?.latest_transaction?.date) return payload.latest_transaction
  if (payload?.latest_transaction_date) return { date: String(payload.latest_transaction_date) }
  return null
}
// keep-alive 缓存后，切离 /holdings 时置 false：顶栏 Teleport 统计区立即卸载，不串页
const isRouteActive = ref(true)

const route = useRoute()
const router = useRouter()
const goToImportFlow = () => {
  router.push('/data-center/import-flow')
}
const holdingsSearch = ref('')
const industryL1Filter = ref('')  // 从 URL ?l1_industry= 注入的一级行业筛选
const searchInputRef = ref<HTMLInputElement | null>(null)

// ── 快捷决策筛选胶囊：1 秒筛出今日行动清单，与搜索框、行业筛选叠加（AND）生效 ──
type QuickFilterKey = 'all' | 'buy' | 'sell' | 'high_rise' | 'loss'
const QUICK_FILTER_OPTIONS: { key: QuickFilterKey; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'buy', label: '可买' },
  { key: 'sell', label: '待卖' },
  { key: 'high_rise', label: '翻倍' },
  { key: 'loss', label: '亏损' },
]
const quickFilter = ref<QuickFilterKey>('all')

// ── 核心/完整视图切换：核心视图隐藏涨幅3/市值/数量/成本/风险 5 个次级明细列，
//    减少 1440px 屏幕下的横向滚动；偏好持久化到 localStorage，默认 core ──
type ViewMode = 'core' | 'full'
const VIEW_MODE_STORAGE_KEY = 'invest-holdings-view-mode'
const viewMode = ref<ViewMode>(localStorage.getItem(VIEW_MODE_STORAGE_KEY) === 'full' ? 'full' : 'core')
const setViewMode = (mode: ViewMode) => {
    if (viewMode.value === mode) return
    viewMode.value = mode
    localStorage.setItem(VIEW_MODE_STORAGE_KEY, mode)
}
const toPinyinInitials = (text: string) => {
  try { return pinyin(text, { pattern: 'first', toneType: 'none' }).replace(/\s/g, '').toLowerCase() } catch { return '' }
}
// 行业 + 搜索两层基础过滤（快捷胶囊在其上再叠加一层）
const searchFilteredHoldings = computed(() => {
  let list = analysisData.value?.holdings ?? []
  // 一级行业筛选（来自 URL 参数或点击行业列）
  if (industryL1Filter.value) {
    list = list.filter((h: any) => (h.industry_l1 || '') === industryL1Filter.value)
  }
  const q = holdingsSearch.value.trim().toLowerCase()
  if (!q) return list
  return list.filter((h: any) =>
    (h.ts_code || '').toLowerCase().includes(q) ||
    (h.name || '').toLowerCase().includes(q) ||
    toPinyinInitials(h.name || '').includes(q)
  )
})

const matchesQuickFilter = (h: any): boolean => {
  switch (quickFilter.value) {
    case 'buy':       return (h.suggestion || '').toLowerCase() === 'buy'
    case 'sell':      return (h.suggestion || '').toLowerCase().startsWith('sell')
    case 'high_rise': return (h.yearly_growth ?? 0) >= 100  // 涨幅1 ≥ 100%：触发减半关注
    case 'loss':      return Boolean(h.pe_is_loss)
    default:          return true
  }
}

const holdingsSortState = ref<{ prop: string; order: 'ascending' | 'descending' } | null>({
  prop: 'industry_l1_actual',
  order: 'descending',
})

const filteredHoldings = computed(() => {
  const base = quickFilter.value === 'all'
    ? searchFilteredHoldings.value
    : searchFilteredHoldings.value.filter(matchesQuickFilter)

  const sort = holdingsSortState.value
  if (!sort) return base

  const dir = sort.order === 'ascending' ? 1 : -1
  const list = [...base]
  if (sort.prop === 'industry_l1_actual') {
    list.sort((a: any, b: any) => dir * ((a.industry_l1_actual || 0) - (b.industry_l1_actual || 0)))
  } else if (sort.prop === 'ts_code') {
    list.sort((a: any, b: any) => dir * (a.ts_code || '').localeCompare(b.ts_code || ''))
  } else if (sort.prop === '_rt_change_pct') {
    list.sort((a: any, b: any) => {
      const hasA = a._rt_change_pct != null
      const hasB = b._rt_change_pct != null
      if (!hasA && !hasB) return 0
      if (!hasA) return 1
      if (!hasB) return -1
      return dir * (a._rt_change_pct - b._rt_change_pct)
    })
  } else if (sort.prop === 'yearly_growth') {
    list.sort((a: any, b: any) => {
      const hasA = a.yearly_growth != null
      const hasB = b.yearly_growth != null
      if (!hasA && !hasB) return 0
      if (!hasA) return 1
      if (!hasB) return -1
      return dir * (a.yearly_growth - b.yearly_growth)
    })
  } else if (sort.prop === 'rise_from_3y_low_pct') {
    list.sort((a: any, b: any) => {
      const hasA = a.rise_from_3y_low_pct != null
      const hasB = b.rise_from_3y_low_pct != null
      if (!hasA && !hasB) return 0
      if (!hasA) return 1
      if (!hasB) return -1
      return dir * (a.rise_from_3y_low_pct - b.rise_from_3y_low_pct)
    })
  } else if (sort.prop === 'rise_from_all_low_pct') {
    list.sort((a: any, b: any) => {
      const hasA = a.rise_from_all_low_pct != null
      const hasB = b.rise_from_all_low_pct != null
      if (!hasA && !hasB) return 0
      if (!hasA) return 1
      if (!hasB) return -1
      return dir * (a.rise_from_all_low_pct - b.rise_from_all_low_pct)
    })
  }
  return list
})

// 胶囊角标计数：基于「行业+搜索」基础集统计，点击后即所见数量
const quickFilterCounts = computed<Record<QuickFilterKey, number>>(() => {
  const counts: Record<QuickFilterKey, number> = { all: 0, buy: 0, sell: 0, high_rise: 0, loss: 0 }
  for (const h of searchFilteredHoldings.value) {
    counts.all++
    const s = (h.suggestion || '').toLowerCase()
    if (s === 'buy') counts.buy++
    if (s.startsWith('sell')) counts.sell++
    if ((h.yearly_growth ?? 0) >= 100) counts.high_rise++
    if (h.pe_is_loss) counts.loss++
  }
  return counts
})

// 点击行业列一级行业名：聚焦该行业全部持仓；再次点击同一行业则清空
const toggleIndustryFilter = (row: any) => {
  const l1 = row.industry_l1 || ''
  if (!l1) return
  industryL1Filter.value = industryL1Filter.value === l1 ? '' : l1
}

// ── 表格底部汇总小计：基于当前 filteredHoldings 动态计算 ──
const isFiltered = computed(() =>
  !!(holdingsSearch.value.trim() || industryL1Filter.value || quickFilter.value !== 'all')
)
const summaryStats = computed(() => {
  let mv = 0
  let pnl = 0
  for (const h of filteredHoldings.value) {
    mv += h.market_value || 0
    pnl += h.profit || 0
  }
  return { count: filteredHoldings.value.length, mv, pnl }
})
const summaryMvPct = computed(() => {
  const total = analysisData.value?.effective_total_assets ?? analysisData.value?.total_assets
  if (!total || total <= 0) return null
  return ((summaryStats.value.mv / total) * 100).toFixed(1)
})

const tradeDialogVisible = ref(false)
const tradeStock = ref<any>(null)
const tradeType = ref<'BUY' | 'SELL' | 'SPLIT' | 'RIGHTS' | 'DIVIDEND' | 'DIVIDEND_TAX' | 'TRANSFER_OUT'>('BUY')
const editCostVisible = ref(false)
const editCostStock = ref<any>(null)
const detailVisible = ref(false)
const detailStock = ref<any>(null)
const riskDetailVisible = ref(false)
const riskDetailStock = ref<any>(null)
const openRowRiskDetail = (row: any) => {
    riskDetailStock.value = row
    riskDetailVisible.value = true
}
const handleRowClick = (row: any, column: any) => {
    if (!row || !column) return
    if (
        column.property === 'ts_code' ||
        column.property === 'industry_l1_actual' ||
        column.label === '股票' ||
        column.label === '行业' ||
        column.label === '操作'
    ) {
        return
    }
    openRowRiskDetail(row)
}

// 当前账户持仓实际涉及的市场
const hasAHoldings = computed(() =>
    (analysisData.value?.holdings || []).some((h: any) => !h.ts_code?.endsWith('.HK'))
)
const hasHKHoldings = computed(() =>
    (analysisData.value?.holdings || []).some((h: any) => h.ts_code?.endsWith('.HK'))
)
const lowPriceBasisNote = computed(() => {
    if ((analysisData.value?.holdings || []).some((h: any) => ['official', 'windows_history', 'windows_backup'].includes(h.price_source))) {
        return '持仓现价优先使用实时行情，缺失时标明收盘兜底及日期。A 股历史低点使用验收后的盘后前复权数据，未验收时留空；PB/PE 使用正式库的新财务及验证结果，港股保持原流程。'
    }
    if (hasAHoldings.value && hasHKHoldings.value) {
        return '低价口径说明：A 股与港股现在都以 market.db 的前复权日线为准；最近一年/三年按自然日窗口计算，历史最低价按数据库已覆盖历史计算。若券商软件切到了不复权或后复权，数值会不同；港股在重刷历史日线前，旧缓存也可能短暂保留旧口径。'
    }
    if (hasHKHoldings.value) {
        return '低价口径说明：当前港股低价按 market.db 的前复权日线计算；最近一年/三年按自然日窗口计算，历史最低价按数据库已覆盖历史计算。若券商软件切到了不复权或后复权，数值会不同；重刷历史日线前的旧缓存也可能短暂保留旧口径。'
    }
    return '低价口径说明：当前 A 股低价按 market.db 的前复权日线计算；最近一年/三年按自然日窗口计算，历史最低价按数据库已覆盖历史计算。若券商软件切到了不复权或后复权，数值会不同。'
})

// Row action handlers
const openRowDetail = (row: any) => {
    if (isDelistedStock(row)) {
        ElMessage.warning(`${row.name || row.ts_code}（${row.ts_code}）已退市`)
        return
    }
    detailStock.value = row
    detailVisible.value = true
}

const openRowEditCost = (row: any) => {
    editCostStock.value = row
    editCostVisible.value = true
}

const openRowDelete = async (row: any) => {
    try {
        await ElMessageBox.confirm(
            `确认删除「${row.name}」？此操作将清除该股票的所有持仓和交易记录，不可撤销。`,
            '删除持仓',
            { confirmButtonText: '确认删除', cancelButtonText: '取消', type: 'warning' }
        )
        await api.delete(`/api/holdings/${encodeURIComponent(currentAccountId.value)}/${encodeURIComponent(row.ts_code)}`)
        ElMessage.success(`已删除 ${row.name}`)
        notifyHoldingsChanged(currentAccountId.value)
        fetchAnalysis(true)
        store.fetchAccounts()
    } catch (e: any) {
        if (e === 'cancel' || e === 'close') return
        ElMessage.error(e.response?.data?.detail || '删除失败')
    }
}

const openRowArchive = async (row: any) => {
    try {
        await ElMessageBox.confirm(
            `确认将「${row.name}」归档到已清仓股票？`,
            '归档确认',
            { confirmButtonText: '归档', cancelButtonText: '取消', type: 'info' }
        )
        await api.post(`/api/archived/${encodeURIComponent(currentAccountId.value)}`, {
            ts_code: row.ts_code, stock_name: row.name
        })
        ElMessage.success(`${row.name} 已归档`)
        notifyHoldingsChanged(currentAccountId.value)
        fetchAnalysis(true)
        store.fetchAccounts()
    } catch (e: any) {
        if (e === 'cancel' || e === 'close') return
        ElMessage.error(e.response?.data?.detail || '归档失败')
    }
}

const onDialogSuccess = () => {
    notifyHoldingsChanged(currentAccountId.value)
    fetchAnalysis(true)
    store.fetchAccounts()
}

// Called when a transaction is deleted/re-recorded inside StockDetailDialog.
// Awaits fetchAnalysis so we can push the fresh row back into detailStock,
// keeping all top stats (incl. actual_weight) in sync with the updated holdings.
const onTransactionChanged = async (affectedAccountId?: unknown) => {
    const cur = currentAccountId.value
    const affected = (typeof affectedAccountId === 'string' && affectedAccountId) || cur
    notifyHoldingsChanged(affected)
    if (affected !== cur) {
        store.fetchAccounts()
        return
    }
    await fetchAnalysis(true)
    store.fetchAccounts()
    if (detailVisible.value && detailStock.value) {
        const fresh = analysisData.value?.holdings?.find(
            (h: any) => h.ts_code === detailStock.value?.ts_code
        )
        if (fresh) {
            detailStock.value = fresh
        } else {
            // Stock no longer in holdings (e.g. last transaction deleted)
            detailVisible.value = false
            detailStock.value = null
            ElMessage.info('该股票已不在当前持仓中')
        }
    }
}

const handleTradeSuccess = async (payload?: { ts_code: string; name: string; type: string }) => {
    notifyHoldingsChanged(currentAccountId.value)
    await fetchAnalysis(true)
    store.fetchAccounts()
    if (payload?.type === 'SELL' && payload.ts_code) {
        const h = analysisData.value?.holdings?.find((h: any) => h.ts_code === payload.ts_code)
        if (h && h.quantity === 0) {
            // 系统已在 SELL 时自动写入归档，无需再次弹窗让用户手动归档
            ElMessage.success(`${payload.name} 已清仓，归档记录已自动更新`)
        }
    }
}

// 递增请求序号：快速切换账户或成交重算时，旧请求/旧轮询不能覆盖新版本持仓
let analysisReqId = 0
let analysisReqAccId = ''
let analysisReqRev = -1
let lastLoadedAccountId = ''
let lastLoadedRev = -1

const fetchAnalysis = async (force = false) => {
    const reqAccountId = currentAccountId.value
    if (!reqAccountId) return
    const reqId = ++analysisReqId
    const reqRev = getAccountRevision(reqAccountId)
    analysisReqAccId = reqAccountId
    analysisReqRev = reqRev
    loading.value = true
    try {
        const res = await holdingsService.analyzeHoldings(reqAccountId, { force })
        if (reqId !== analysisReqId || reqAccountId !== currentAccountId.value) return
        if (getAccountRevision(reqAccountId) !== reqRev) {
            if (isRouteActive.value) {
                void fetchAnalysis(true)
            } else {
                accountDirty = true
            }
            return
        }
        if (res.data.status === 'success') {
            analysisData.value = res.data
            latestTransaction.value = extractLatestTransaction(res.data)
            hasLoadedAnalysis.value = true
            lastLoadedAccountId = reqAccountId
            lastLoadedRev = reqRev
            if (analysisData.value?.holdings) {
                analysisData.value.holdings.sort((a: any, b: any) => (b.industry_actual || 0) - (a.industry_actual || 0))
            }
        } else {
            analysisData.value = null
            latestTransaction.value = extractLatestTransaction(res.data)
            hasLoadedAnalysis.value = true
            if (res.data.status === 'error') {
                lastLoadedAccountId = ''
                lastLoadedRev = -1
                ElMessage.error(res.data.message)
            } else {
                lastLoadedAccountId = reqAccountId
                lastLoadedRev = reqRev
            }
        }
    } catch (e) {
        if (reqId === analysisReqId) {
            lastLoadedAccountId = ''
            lastLoadedRev = -1
            console.error(e)
        }
    } finally {
        if (reqId === analysisReqId) loading.value = false
    }
}

let quotePollInFlight = false
const pollQuotes = async () => {
    if (!analysisData.value?.holdings?.length || quotePollInFlight) return
    quotePollInFlight = true
    const accountId = currentAccountId.value
    const startReqId = analysisReqId
    const startRev = getAccountRevision(accountId)
    const startSnapshot = analysisData.value
    try {
        const codes = startSnapshot.holdings
            .map((h: any) => h.ts_code)
            .filter((code: string) => !!code)
        const res = await quotesService.getQuotes(codes)
        if (
            accountId !== currentAccountId.value ||
            startReqId !== analysisReqId ||
            startRev !== getAccountRevision(accountId) ||
            analysisData.value !== startSnapshot ||
            !analysisData.value
        ) {
            return
        }
        if (res.data.status === 'success' && res.data.data) {
            const quotes = res.data.data
            quoteStatus.value = { last_fetch: res.data.last_fetch, is_trading: res.data.is_trading, is_a_trading: res.data.is_a_trading, is_hk_trading: res.data.is_hk_trading, count: res.data.count }
            const inTradingSession = !!(res.data.is_a_trading || res.data.is_hk_trading)
            if (analysisData.value.current_pb_enabled) {
                // 非交易时段价格/PB/评分不会变：跳过整表重算，仅刷新行情状态徽标（60s 轻量检查）
                if (!inTradingSession) return
                // Prices, PB, scores and sector caps must share one server calculation.
                // Preserve the user's row order when replacing the coherent snapshot.
                const response = await holdingsService.analyzeHoldings(accountId)
                if (
                    accountId !== currentAccountId.value ||
                    startReqId !== analysisReqId ||
                    startRev !== getAccountRevision(accountId) ||
                    analysisData.value !== startSnapshot ||
                    response.data.status !== 'success'
                ) {
                    return
                }
                const ordered = orderSnapshotHoldings(analysisData.value.holdings, response.data.holdings)
                analysisData.value = { ...response.data, holdings: ordered }
                latestTransaction.value = extractLatestTransaction(response.data)
                lastLoadedAccountId = accountId
                lastLoadedRev = startRev
                return
            }
            let totalAssets = 0
            let priceChanged = false
            for (const h of analysisData.value.holdings) {
                const rawFx = Number(h.fx_rate)
                const inferredFx = (
                    !(Number.isFinite(rawFx) && rawFx > 0)
                    && typeof h.ts_code === 'string' && h.ts_code.toUpperCase().endsWith('.HK')
                    && (h.price || 0) > 0 && (h.quantity || 0) > 0 && (h.market_value || 0) > 0
                ) ? (h.market_value / (h.price * h.quantity)) : 1
                const fx = Number.isFinite(rawFx) && rawFx > 0 ? rawFx : inferredFx
                if (!(Number.isFinite(rawFx) && rawFx > 0) && fx !== 1) {
                    h.fx_rate = fx
                }
                const q = quotes[h.ts_code]
                if (q && q.price > 0) {
                    h.price_source = 'realtime'
                    h.price_time = q.quote_time || q.time || null
                    h.price_date = null
                    h.yearly_growth = riseFromLow(q.price, h.low_252d)
                    h.rise_from_3y_low_pct = riseFromLow(q.price, h.low_756d)
                    h.rise_from_all_low_pct = riseFromLow(q.price, h.low_all)
                    // change_pct 可能在价格不变时也刷新（快照口径/复权），单独更新
                    if (h._rt_change_pct !== q.change_pct) h._rt_change_pct = q.change_pct
                    if (h.price !== q.price) {
                        priceChanged = true
                        h.price = q.price
                        const priceCny = h.price * fx
                        const exactMv = priceCny * (h.quantity || 0)
                        h.market_value = Math.round(exactMv)
                        const hasTotalCost = typeof h.total_cost === 'number' && Number.isFinite(h.total_cost)
                        if (hasTotalCost) {
                            h.cost_recovered = h.total_cost <= 0
                            h.profit = Math.round(exactMv - h.total_cost)
                            if (h.total_cost > 0) {
                                h.profit_pct = Math.round(((exactMv - h.total_cost) / h.total_cost) * 10000) / 100
                            } else {
                                h.profit_pct = 0
                            }
                        } else if (h.cost > 0 || h.cost_recovered) {
                            h.profit = Math.round((priceCny - (h.cost || 0)) * (h.quantity || 0))
                            if (h.cost > 0 && !h.cost_recovered) {
                                h.profit_pct = Math.round(((priceCny - h.cost) / h.cost) * 10000) / 100
                            }
                        }
                    }
                }
                totalAssets += (h.price || 0) * fx * (h.quantity || 0)
            }
            if (priceChanged) {
                const bookTotal = Math.round((totalAssets + (analysisData.value.cash_balance ?? 0)) * 100) / 100
                const effTotal = Math.round((bookTotal + Number(analysisData.value.reserve_cash ?? 0)) * 100) / 100
                analysisData.value.total_assets = bookTotal
                analysisData.value.effective_total_assets = effTotal
                const l1ActualTotals: Record<string, number> = {}
                const indActualTotals: Record<string, number> = {}
                for (const h of analysisData.value.holdings) {
                    const w = effTotal > 0 ? Math.round(((h.market_value || 0) / effTotal) * 10000) / 10000 : 0
                    h.actual_weight = w
                    const l1 = h.industry_l1 || ''
                    if (l1) l1ActualTotals[l1] = (l1ActualTotals[l1] || 0) + w
                    const ind = h.industry || ''
                    if (ind) indActualTotals[ind] = (indActualTotals[ind] || 0) + w
                }
                for (const h of analysisData.value.holdings) {
                    const l1 = h.industry_l1 || ''
                    const ind = h.industry || ''
                    if (l1) h.industry_l1_actual = Math.round((l1ActualTotals[l1] || 0) * 10000) / 10000
                    if (ind) h.industry_actual = Math.round((indActualTotals[ind] || 0) * 10000) / 10000
                    h.industry_overweight = Boolean(l1 && (l1ActualTotals[l1] || 0) >= 0.05)
                }
                if (Array.isArray(analysisData.value.industry_distribution)) {
                    for (const row of analysisData.value.industry_distribution) {
                        if (row.industry && row.industry in indActualTotals) {
                            row.actual_weight = Math.round((indActualTotals[row.industry] || 0) * 10000) / 10000
                        }
                    }
                }
                if (Array.isArray(analysisData.value.l1_distribution)) {
                    for (const row of analysisData.value.l1_distribution) {
                        if (row.industry && row.industry in l1ActualTotals) {
                            row.actual_weight = Math.round((l1ActualTotals[row.industry] || 0) * 10000) / 10000
                        }
                    }
                }
            }
        }
    } catch { /* silent */ }
    finally { quotePollInFlight = false }
}

// 智能轮询：盘中 8s；非交易时段降频为 60s 轻量检查（页面隐藏/路由 deactivated 时自动暂停）
const quotePolling = useSmartPolling({
    callback: pollQuotes,
    getIntervalMs: () => (quoteStatus.value?.is_a_trading || quoteStatus.value?.is_hk_trading ? 8000 : 60000),
})

// ── Visual helpers ──
const getWeightDiffClass = (row: any) => {
    if (row.actual_weight > row.target_weight * 1.2) return 'text-danger'
    if (row.actual_weight < row.target_weight * 0.8) return 'text-success'
    return ''
}
const getInddiffClass = (row: any) => row.industry_actual > row.industry_target * 1.1 ? 'text-danger-bold' : 'text-muted'

const CUSTOM_SORT_PROPS = new Set([
  'industry_l1_actual',
  'ts_code',
  '_rt_change_pct',
  'yearly_growth',
  'rise_from_3y_low_pct',
  'rise_from_all_low_pct',
  'roe_ttm',
])

const handleSortChange = ({ prop, order }: { prop?: string; order?: 'ascending' | 'descending' | null }) => {
    if (!prop || !order || !CUSTOM_SORT_PROPS.has(prop)) {
        holdingsSortState.value = null
        return
    }
    holdingsSortState.value = { prop, order }
}

// 胜算列 tooltip：绝对胜算概率 P（PB/PE 分项明细）与由其决定的目标仓位 X=2P-1
const probTooltip = (row: any): string => {
    const pct = (v: number | null | undefined) => v == null ? '—' : `${Math.round(v * 100)}%`
    const targetX = row.win_prob == null ? '—' : `${Math.max(0, Math.round((2 * row.win_prob - 1) * 100))}%`
    // 亏损股（pe_is_loss）：PE 胜算固定 50%，明确标注而非「缺失」，防止误读为数据未取到
    const pePart = row.pe_is_loss ? '50.0%（亏损）' : (row.win_prob_pe == null ? '缺失，回退纯PB' : pct(row.win_prob_pe))
    return `绝对胜算概率 P=${pct(row.win_prob)}（PB胜算 ${pct(row.win_prob_pb)} / PE胜算 ${pePart}），决定目标仓位 X=2P-1=${targetX}；PB 底线锚点 ${row.anchor_pb ?? '—'}`
}

const getProbColor = (prob: number) => {
    if (prob >= 0.9) return 'var(--success-color)'
    if (prob >= 0.7) return 'var(--primary-color)'
    if (prob >= 0.5) return 'var(--warning-color)'
    return 'var(--danger-color)'
}

// 与组合总览三档一致：超配 >5%（红）/ 适中 3–5%（橙）/ 低配 ≤3%（绿）
const getIndustryTierClass = (row: any) => {
  const w = row?.industry_l1_actual
  if (w == null || !Number.isFinite(w)) return ''
  if (w > 0.05) return 'ind-tier-over'
  if (w > 0.03) return 'ind-tier-mid'
  return 'ind-tier-low'
}
const getIndustryTierTitle = (row: any) => {
  const w = row?.industry_l1_actual
  const pct = w != null && Number.isFinite(w) ? `${(w * 100).toFixed(1)}%` : ''
  const clickHint = row?.industry_l1 ? '；点击按该行业筛选对比' : ''
  if (w != null && w > 0.05) return `一级行业超配 (${pct} > 5%)，暂停加仓${clickHint}`
  if (w != null && w > 0.03) return `一级行业适中 (${pct}，3–5%)${clickHint}`
  if (w != null) return `一级行业低配 (${pct} ≤ 3%)${clickHint}`
  return row?.industry_l1 ? '点击按该行业筛选对比' : undefined
}

const getScoreClass = (score: number | null | undefined) => {
  if (score == null) return ''
  if (score >= 85) return 'score-high'
  if (score >= 70) return 'score-good'
  if (score >= 55) return 'score-mid'
  return 'score-low'
}


// 涨幅列视觉降噪：平时中性深灰；≤10% 点亮翡翠绿（接近低点区间），
// ≥100% 点亮朱红（触及翻倍减半线，高位关注减半）；其余温和区间保持中性
const getRiseClass = (v: number | null | undefined): string => {
    if (v == null || !Number.isFinite(v)) return ''
    if (v <= 10) return 'rise-low'
    if (v >= 100) return 'rise-high'
    return ''
}

const getRowClass = ({ row }: { row: any }) => {
    const s = (row.suggestion || '').toLowerCase()
    if (s === 'buy')        return 'row-buy'
    if (s.startsWith('sell')) return 'row-sell'
    if (s === 'hold')       return 'row-hold'
    return ''
}

// 顶栏右上角挂载槽（App.vue #header-right-slot）：单元测试等场景可能未挂载 App.vue，
// 检测不到时 Teleport 不渲染，避免运行时报错。
const headerSlotReady = ref(false)

// Header stats
const totalMarketValue = computed(() => {
    // pollQuotes() 刷新后 holdings[i].market_value 会变化，需实时重算
    const holdings = analysisData.value?.holdings
    if (!holdings?.length) return analysisData.value?.total_market_value ?? 0
    return holdings.reduce((sum: number, h: any) => sum + (h.market_value || 0), 0)
})
const positionRatio = computed(() => {
    const total = analysisData.value?.effective_total_assets ?? analysisData.value?.total_assets
    if (!total || total <= 0) return '—'
    return ((totalMarketValue.value / total) * 100).toFixed(1)
})

// Format large number: 1234567 → 123.5万
const fmtBig = (n: number) => {
    if (!n) return '—'
    if (n >= 1e8) return (n / 1e8).toFixed(2) + '亿'
    if (n >= 1e4) return (n / 1e4).toFixed(2) + '万'
    return n.toLocaleString('zh-CN', { maximumFractionDigits: 0 })
}


// ── 持仓明细表格：吸底水平滚动条（表格横向溢出时钉在视口底部） ──
const holdingsTableRef = ref<any>(null)
const stickyScrollbarRef = ref<HTMLElement | null>(null)
const {
    hasHorizontalOverflow,
    spacerWidth,
    scrollLeft: tableScrollLeft,
    maxScrollLeft: tableMaxScrollLeft,
    onStickyScroll,
    handleTableWheel,
    scrollByDelta: scrollTableHorizontally,
    syncMetrics: syncTableScroll,
} = useStickyTableHorizontalScroll(holdingsTableRef, stickyScrollbarRef)

// 筛选、切账户、切 Tab、切换核心/完整视图、拖拽列宽后立即重算溢出状态与吸底轨道宽度
watch([filteredHoldings, activeTab, loading, viewMode], () => { nextTick(syncTableScroll) })

let accountDirty = false
watch(currentAccountId, () => {
  // 无论是否激活，切账户立刻作废旧在途请求、清空旧数据并关闭账户相关弹窗，保证严格账户隔离
  analysisReqId++
  analysisReqAccId = ''
  analysisReqRev = -1
  lastLoadedAccountId = ''
  lastLoadedRev = -1
  analysisData.value = null
  latestTransaction.value = null
  hasLoadedAnalysis.value = false
  loading.value = false
  initialAnalysisDone = false
  tradeDialogVisible.value = false
  editCostVisible.value = false
  detailVisible.value = false
  detailStock.value = null
  tradeStock.value = null
  editCostStock.value = null
  if (!isRouteActive.value) {
    quotePolling.stop()
    accountDirty = true
    return
  }
  accountDirty = false
  fetchAnalysis().then(() => {
    initialAnalysisDone = true
    if (isRouteActive.value) quotePolling.start()
  })
}, { flush: 'sync' })
const normalizeQueryL1 = (val: unknown): string => {
  const raw = Array.isArray(val) ? val[0] : val
  return raw ? String(raw).trim() : ''
}

const syncIndustryFilterFromRoute = (val: unknown) => {
  const next = normalizeQueryL1(val)
  if (next !== industryL1Filter.value) {
    industryL1Filter.value = next
  }
  if (next) {
    activeTab.value = 'holdings'
  }
}

watch(() => route.query.l1_industry, (val) => {
  if (!isRouteActive.value) return
  syncIndustryFilterFromRoute(val)
})

// ── 键盘快捷键：`/` 聚焦搜索框；焦点在搜索框内按 Escape 清空并失焦 ──
const anyDialogOpen = computed(() =>
  tradeDialogVisible.value || editCostVisible.value || detailVisible.value
)
const isTypingTarget = (el: EventTarget | null): boolean => {
  const t = el as HTMLElement | null
  if (!t?.tagName) return false
  return t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable
}
const onGlobalKeydown = (e: KeyboardEvent) => {
  // 弹窗打开时完全不拦截按键，避免 / 把焦点从对话框后的隐藏搜索框抢走
  if (anyDialogOpen.value) return
  if (e.key === '/' && activeTab.value === 'holdings' && !isTypingTarget(e.target)) {
    e.preventDefault()
    searchInputRef.value?.focus()
  } else if (e.key === 'Escape' && e.target === searchInputRef.value) {
    holdingsSearch.value = ''
    searchInputRef.value?.blur()
  }
}
// keep-alive 缓存页不能拦截其他页面的按键：激活时绑定、离开/卸载时清理（幂等防双绑）
let globalKeysBound = false
const bindGlobalKeys = () => {
  if (globalKeysBound) return
  window.addEventListener('keydown', onGlobalKeydown)
  globalKeysBound = true
}
const unbindGlobalKeys = () => {
  if (!globalKeysBound) return
  window.removeEventListener('keydown', onGlobalKeydown)
  globalKeysBound = false
}

let initialAnalysisDone = false
onMounted(() => {
  bindGlobalKeys()
  // 读取 URL 参数中的一级行业筛选（从组合总览/自选股跳转而来）
  syncIndustryFilterFromRoute(route.query.l1_industry)
  headerSlotReady.value = !!document.getElementById("header-right-slot")
  nextTick(syncTableScroll)
  fetchAnalysis().then(() => {
    initialAnalysisDone = true
    // 首次整表数据就绪后再开始轮询；若此时页面已被 deactivate，则由 onActivated 接手启动
    if (isRouteActive.value) quotePolling.start()
  })
})

onActivated(() => {
  isRouteActive.value = true
  const curAcc = currentAccountId.value || ''
  const curRev = getAccountRevision(curAcc)
  const inFlightMatches = loading.value && analysisReqAccId === curAcc && analysisReqRev === curRev
  const needRefresh = !inFlightMatches && (accountDirty || curAcc !== lastLoadedAccountId || curRev !== lastLoadedRev)
  if (needRefresh) {
    accountDirty = false
    fetchAnalysis().then(() => {
      initialAnalysisDone = true
      if (isRouteActive.value) quotePolling.start()
    })
  }
  bindGlobalKeys()
  // keep-alive 缓存实例不会重跑 mounted：统一同步新增/变更/移除后的 ?l1_industry= 筛选参数
  syncIndustryFilterFromRoute(route.query.l1_industry)
  // DOM 重新挂回页面后重算吸底水平滚动条尺寸
  nextTick(syncTableScroll)
  // 重启智能轮询（若正在重拉新账户则等回包后再启动，避免向旧数据注入价格）
  if (!needRefresh && initialAnalysisDone) quotePolling.start()
})

onDeactivated(() => {
  isRouteActive.value = false
  quotePolling.stop()
  unbindGlobalKeys()
})

onUnmounted(unbindGlobalKeys)
</script>

<style scoped>
/* ══════════════════════════════════════════
   PAGE HEADER — hero asset display
   ══════════════════════════════════════════ */
.holdings-analysis { padding: 0; }


/* ══════════════════════════════════════════
   TOPBAR — 单行顶部操作带（模式切换 + 筛选 | 行情状态 + 交易操作）
   ══════════════════════════════════════════ */
.ha-topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.ha-topbar-left,
.ha-topbar-right {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
/* 快捷胶囊加入后控件更多：窄屏允许左区自然换行，宽屏仍保持单行 */
.ha-topbar-left {
  flex-wrap: wrap;
  row-gap: 8px;
}
.ha-topbar-divider {
  width: 1px;
  height: 22px;
  background: var(--border-color);
  flex-shrink: 0;
}

/* 轻量分段切换器（对齐全站统一胶囊风格） */
.ha-mode-tabs {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-color);
  flex-shrink: 0;
}
.ha-mode-tab {
  height: 26px;
  display: inline-flex;
  align-items: center;
  padding: 0 11px;
  border: none;
  border-radius: 7px;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 500;
  font-family: inherit;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}
.ha-mode-tab:hover { color: var(--text-secondary); }
.ha-mode-tab.is-active {
  background: rgba(255, 255, 255, 0.12);
  color: #f8fafc;
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25);
}
[data-theme="light"] .ha-mode-tabs {
  background: rgba(15, 23, 42, 0.045);
}
[data-theme="light"] .ha-mode-tab.is-active {
  background: #ffffff;
  color: #0f172a;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.10);
}

.account-pill {
  display: inline-flex; align-items: center;
  padding: 4px 12px;
  border-radius: 20px;
  background: rgba(255, 255, 255, 0.07);
  border: 1px solid rgba(255, 255, 255, 0.10);
  font-size: 13px;
  font-weight: 600;
  color: var(--text-color);
  letter-spacing: 0.01em;
}

.live-badge {
  display: inline-flex; align-items: center; gap: 5px;
  padding: 3px 10px;
  border-radius: 20px;
  background: rgba(128, 128, 128, 0.10);
  font-size: 11.5px;
  color: var(--text-muted);
}
.live-badge.active {
  background: rgba(48, 209, 88, 0.10);
  color: var(--success-color);
}
.live-dot {
  width: 5px; height: 5px;
  border-radius: 50%;
  background: currentColor;
  flex-shrink: 0;
}
.live-badge.active .live-dot {
  animation: pulse-dot 1.5s ease-in-out infinite;
}
@keyframes pulse-dot {
  0%, 100% { opacity: 1; box-shadow: 0 0 0 0 rgba(48, 209, 88, 0.5); }
  50% { opacity: 0.7; box-shadow: 0 0 0 4px rgba(48, 209, 88, 0); }
}
.live-time { font-size: 10.5px; opacity: 0.6; margin-left: 2px; }

/* ══════════════════════════════════════════
   TOP-BAR ASSET STATS — Teleport 注入 #header-right-slot
   紧凑精致，适配 56px 顶栏（Teleport 内容仍带本组件 scope 属性，scoped 样式生效）
   ══════════════════════════════════════════ */
.ha-top-stats {
  display: flex;
  align-items: center;
  gap: 0;
}
.ha-top-stat {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  padding: 0 14px;
}
.ha-top-divider {
  width: 1px;
  height: 26px;
  background: rgba(255, 255, 255, 0.10);
  flex-shrink: 0;
}
.ha-top-label {
  font-size: 10px;
  color: var(--text-muted);
  letter-spacing: 0.06em;
  line-height: 1.1;
  margin-bottom: 2px;
  white-space: nowrap;
}
.ha-top-value {
  font-size: 14.5px;
  font-weight: 700;
  font-family: 'SF Mono', 'JetBrains Mono', 'Fira Code', 'Cascadia Code', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
  color: var(--text-color);
  letter-spacing: -0.01em;
  line-height: 1.2;
  white-space: nowrap;
}
[data-theme="light"] .ha-top-divider {
  background: rgba(0, 0, 0, 0.10);
}
@media (max-width: 900px) {
  .ha-top-stat { padding: 0 8px; }
  .ha-top-value { font-size: 13.5px; }
}

/* search + count + 视图切换已并入 .ha-topbar-left（见上方 TOPBAR 区块） */

/* ══════════════════════════════════════════
   ACTION BAR (top toolbar buttons)
   ══════════════════════════════════════════ */
.action-bar {
  display: flex;
  align-items: center;
  gap: 8px;
}
.action-group-btns {
  display: flex;
  align-items: center;
  gap: 4px;
}
/* Row action column buttons */
.row-action-group {
  display: flex;
  gap: 4px;
  justify-content: center;
  align-items: center;
}
/* 操作列：极简文字链接（去灰砖墙），行 hover 时才按主次点亮语义色 */
.row-action-btn {
  padding: 3px 6px;
  border-radius: 5px;
  background: transparent;
  border: none;
  color: var(--text-secondary);
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  font-family: inherit;
  transition: color 0.15s ease, background 0.15s ease;
  white-space: nowrap;
}
.row-action-btn:hover {
  background: rgba(128, 128, 128, 0.09);
}
/* 「删除」默认极淡，仅自身 hover 时呈 danger + 极淡红底 */
.row-action-btn--danger {
  color: var(--text-muted);
}
.row-action-btn--danger:hover {
  color: var(--danger-color);
  background: rgba(220, 38, 38, 0.07);
}
/* 「归档」保持琥珀语义 */
.row-action-btn--archive {
  color: var(--warning-color);
  opacity: 0.85;
}
/* 行 hover：明细→主色、编辑→正文级、归档→琥珀（删除仍守极淡） */
.holdings-table :deep(.el-table__body tr:hover .row-action-btn--detail) {
  color: var(--primary-color);
}
.holdings-table :deep(.el-table__body tr:hover .row-action-btn--edit) {
  color: var(--text-color);
}
.holdings-table :deep(.el-table__body tr:hover .row-action-btn--archive) {
  color: var(--warning-color);
  opacity: 1;
}

.action-divider {
  width: 1px;
  height: 20px;
  background: rgba(255, 255, 255, 0.12);
  flex-shrink: 0;
}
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
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
  white-space: nowrap;
}
.action-btn:hover {
  background: rgba(255, 255, 255, 0.10);
  border-color: rgba(255, 255, 255, 0.18);
  transform: translateY(-1px);
}
.action-btn:disabled {
  opacity: 0.30;
  cursor: not-allowed;
  transform: none;
}
/* 买入＝主色实心（唯一 CTA）；卖出＝柔和描边次级；公司行动＝中性 ghost（走 .action-btn 基础样式） */
.action-btn--buy {
  background: var(--primary-color);
  border-color: transparent;
  color: #fff;
  font-weight: 600;
}
.action-btn--buy:hover:not(:disabled) {
  background: var(--primary-hover);
  border-color: transparent;
  box-shadow: 0 3px 10px var(--primary-glow);
}
.action-btn--sell {
  background: transparent;
  border-color: color-mix(in srgb, var(--text-secondary) 45%, transparent);
  color: var(--text-color);
}
.action-btn--sell:hover:not(:disabled) {
  background: var(--card-bg-hover);
  border-color: var(--text-secondary);
}
.action-btn--entry {
  color: var(--primary-color);
  border-color: rgba(37, 99, 235, 0.40);
  background: rgba(37, 99, 235, 0.08);
}
.action-btn--entry:hover:not(:disabled) {
  background: rgba(37, 99, 235, 0.16);
  border-color: var(--primary-color);
}
.action-btn--danger {
  background: rgba(255, 69, 58, 0.10);
  border-color: rgba(255, 69, 58, 0.20);
  color: var(--danger-color);
}
.action-btn--danger:hover:not(:disabled) {
  background: rgba(255, 69, 58, 0.18);
  border-color: rgba(255, 69, 58, 0.35);
  box-shadow: 0 3px 10px rgba(255, 69, 58, 0.12);
}

.delete-warning {
  color: var(--warning-color);
  font-size: 13px;
  margin-bottom: 16px;
  padding: 10px 14px;
  background: rgba(255, 214, 10, 0.08);
  border: 1px solid rgba(255, 214, 10, 0.15);
  border-radius: 8px;
}
.search-wrap {
  position: relative;
  display: flex; align-items: center;
}
.search-icon {
  position: absolute; left: 10px;
  width: 14px; height: 14px;
  color: var(--text-muted);
  pointer-events: none;
  flex-shrink: 0;
}
.search-input {
  padding: 6px 28px 6px 32px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid rgba(255, 255, 255, 0.08);
  color: var(--text-color);
  font-size: 13px;
  font-family: inherit;
  width: 190px; /* 紧凑宽度：与模式切换/筛选共处一行 */
  outline: none;
  transition: border-color 0.15s, background 0.15s;
}
.search-input::placeholder { color: var(--text-muted); }
.search-input:focus {
  border-color: rgba(37, 99, 235, 0.45);
  background: rgba(37, 99, 235, 0.05);
}
/* 极淡 `/` 键帽提示：悬浮在搜索框右缘，输入有内容时由 v-if 隐藏 */
.search-kbd {
  position: absolute;
  right: 8px;
  top: 50%;
  transform: translateY(-50%);
  padding: 1px 5px;
  border-radius: 4px;
  border: 1px solid rgba(255, 255, 255, 0.10);
  background: rgba(255, 255, 255, 0.06);
  color: var(--text-muted);
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 10.5px;
  line-height: 15px;
  opacity: 0.7;
  pointer-events: none;
}
.result-count { font-size: 12px; color: var(--text-muted); }
.mobile-table-hint { display: none; }

/* ══════════════════════════════════════════
   VIEW MODE SWITCH — 核心/完整视图紧凑双态切换
   ══════════════════════════════════════════ */
.view-mode-switch {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-color);
}
.view-mode-btn {
  height: 24px;
  display: inline-flex;
  align-items: center;
  padding: 0 9px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--text-muted);
  font-size: 11.5px;
  font-weight: 500;
  font-family: inherit;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}
.view-mode-btn:hover { color: var(--text-secondary); }
.view-mode-btn.is-active {
  background: rgba(255, 255, 255, 0.12);
  color: #f8fafc;
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25);
}
[data-theme="light"] .view-mode-switch {
  background: rgba(15, 23, 42, 0.045);
}
[data-theme="light"] .view-mode-btn.is-active {
  background: #ffffff;
  color: #0f172a;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.10);
}

/* ══════════════════════════════════════════
   QUICK FILTER — 快捷决策胶囊（复用 view-mode-switch 柔和设计语言）
   ══════════════════════════════════════════ */
.quick-filter {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-color);
}
.qf-btn {
  height: 24px;
  display: inline-flex;
  align-items: center;
  padding: 0 9px;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: var(--text-muted);
  font-size: 11.5px;
  font-weight: 500;
  font-family: inherit;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}
.qf-btn:hover { color: var(--text-secondary); }
.qf-btn.is-active {
  background: rgba(255, 255, 255, 0.12);
  color: #f8fafc;
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25);
}
/* 极简计数角标：仅 >0 时渲染，紧凑灰字不抢主视觉 */
.qf-count {
  margin-left: 4px;
  font-size: 10.5px;
  font-weight: 600;
  opacity: 0.65;
  font-variant-numeric: tabular-nums;
}
[data-theme="light"] .quick-filter {
  background: rgba(15, 23, 42, 0.045);
}
[data-theme="light"] .qf-btn.is-active {
  background: #ffffff;
  color: #0f172a;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.10);
}

@media (max-width: 700px) {
  /* 窄屏下顶部操作带自然换行：左右两区各占整行，搜索框弹性铺满 */
  .ha-topbar { gap: 8px; }
  .ha-topbar-left,
  .ha-topbar-right { width: 100%; }
  .live-badge { white-space: nowrap; }
  .search-wrap { flex: 1; min-width: 0; }
  .search-input { width: 100%; box-sizing: border-box; }
  .action-bar { flex-wrap: wrap; }
  .mobile-table-hint { display: block; margin: 0 0 8px; color: var(--text-secondary); font-size: 12px; }
}

/* ══════════════════════════════════════════
   HOLDINGS TABLE — core redesign
   ══════════════════════════════════════════ */
/* 解除 overflow 裁剪，让表头 position: sticky 相对 .layout-main 滚动容器生效；
   横向滚动裁剪仍由 .el-table__header-wrapper { overflow: hidden } 与
   .el-scrollbar__wrap { overflow-x: auto } 各自负责，列宽与吸底滚动条不受影响 */
.holdings-table {
  overflow: visible !important;
}
.holdings-table :deep(.el-table__inner-wrapper) {
  overflow: visible !important;
}

/* 表头行随页面滚动吸顶悬浮（实底背景防止数据行滚过时透字重影）；
   overflow: hidden 顺带裁剪出与外层卡片一致的顶部圆角 */
.holdings-table :deep(.el-table__header-wrapper) {
  position: sticky;
  top: calc(-1 * var(--layout-main-pad-top, 24px));
  z-index: 20;
  overflow: hidden;
  background: var(--card-bg);
  border-radius: 14px 14px 0 0;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.22);
}
[data-theme="light"] .holdings-table :deep(.el-table__header-wrapper) {
  background: var(--card-bg);
  box-shadow: 0 2px 8px rgba(15, 23, 42, 0.06);
}

.holdings-table :deep(.el-table__header th.el-table__cell) {
  padding: 9px 0 !important;
  border-right: 1px solid var(--border-color) !important;
  text-align: center !important;
}
/* 表头严丝合缝单行：任何列都不折行且居中对齐 */
.holdings-table :deep(.el-table__header th.el-table__cell .cell) {
  white-space: nowrap;
  text-align: center !important;
  justify-content: center;
}

/* 拖拽中的竖线指示器 */
.holdings-table :deep(.el-table__column-resize-proxy) {
  border-left: 2px solid var(--primary-color) !important;
}

/* 鼠标悬停在列边缘时高亮把手区域 */
.holdings-table :deep(th.el-table__cell.is-resizable:hover) {
  border-right-color: var(--primary-color) !important;
}
/* 紧凑行高：收紧单元格 padding + 压低两行单元格的行高，一屏多展示 3~4 只 */
.holdings-table :deep(.el-table__body td.el-table__cell) {
  padding: 7px 0 !important;
  border-bottom-color: rgba(255, 255, 255, 0.04) !important;
}
.holdings-table :deep(.el-table__body td.el-table__cell .cell) {
  line-height: 19px;
}
/* 卡片收口：末行去掉分隔线，贴合圆角底边 */
.holdings-table :deep(.el-table__body tr:last-child td.el-table__cell) {
  border-bottom: none !important;
}

/* Row accent: left colored border via first-cell box-shadow（纤细精致 2.5px） */
.holdings-table :deep(tr.row-buy td.el-table__cell:first-child) {
  box-shadow: inset 2.5px 0 0 var(--success-color) !important;
}
.holdings-table :deep(tr.row-sell td.el-table__cell:first-child) {
  box-shadow: inset 2.5px 0 0 var(--danger-color) !important;
}
.holdings-table :deep(tr.row-hold td.el-table__cell:first-child) {
  box-shadow: inset 2.5px 0 0 var(--warning-color) !important;
}

/* Row hover: scan-line glass lift */
.holdings-table :deep(.el-table__body tr:hover td.el-table__cell) {
  background: rgba(255, 255, 255, 0.035) !important;
}

/* ══════════════════════════════════════════
   FIXED LEFT「股票」COLUMN — 不透明实底，横向滚动时文字不透底；
   与 .el-table__header-wrapper 的纵向 sticky 吸顶兼容：固定表头单元格 z-index
   高于普通表头单元格（两者同层绘制，需显式压过 DOM 靠后的普通 th）
   ══════════════════════════════════════════ */
.holdings-table :deep(th.el-table-fixed-column--left) {
  background: var(--card-bg) !important;
  z-index: 3 !important;
}
.holdings-table :deep(td.el-table-fixed-column--left) {
  background: #131823;
  z-index: 2;
}
/* 悬停行必须用「卡片底色 #131823 + rgba(255,255,255,.035)」预合成的实底色，否则半透明叠底会透字 */
.holdings-table :deep(.el-table__body tr:hover td.el-table-fixed-column--left) {
  background: #1b202a !important;
}
/* 固定列右缘细阴影：用 ::after 绘制，避免与 row-buy/sell/hold 首格 inset 强调条 box-shadow 冲突 */
.holdings-table :deep(td.el-table-fixed-column--left)::after,
.holdings-table :deep(th.el-table-fixed-column--left)::after {
  content: '';
  position: absolute;
  top: 0;
  bottom: 0;
  right: -8px;
  width: 8px;
  background: linear-gradient(to right, rgba(0, 0, 0, 0.3), rgba(0, 0, 0, 0));
  pointer-events: none;
}

/* ══════════════════════════════════════════
   STICKY HORIZONTAL SCROLLBAR — 吸底水平滚动条
   ══════════════════════════════════════════ */
/* 不能设 overflow: hidden，否则表头吸顶与吸底滚动条失效；卡片圆角靠表头自身裁剪 */
.holdings-table-shell {
  position: relative;
  background: var(--card-bg);
  border: var(--glass-border);
  border-radius: 14px;
  box-shadow: var(--glass-shadow);
}

/* 隐藏表格最底部冗余的默认水平滚动条（避免滚到底出现两条）；
   .el-scrollbar__wrap 的原生滚动能力保留（滚轮 / 触控板 / Shift+滚轮仍可用） */
.holdings-table :deep(.el-scrollbar__bar.is-horizontal) {
  display: none !important;
}

.sticky-x-scrollbar {
  position: sticky;
  bottom: 0;
  z-index: 25;
  margin-top: 8px;
  padding: 6px 8px;
  border-radius: 10px;
  display: flex;
  align-items: center;
  gap: 8px;
  background: rgba(20, 24, 32, 0.72);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
  border: 1px solid rgba(255, 255, 255, 0.08);
  box-shadow: 0 6px 18px rgba(0, 0, 0, 0.35);
}

.sticky-x-track {
  flex: 1;
  min-width: 0;
  overflow-x: auto;
  overflow-y: hidden;
  height: 14px;
  /* Firefox：常驻可见的细滚动条 */
  scrollbar-width: thin;
  scrollbar-color: rgba(148, 163, 184, 0.55) rgba(255, 255, 255, 0.08);
}

/* macOS / WebKit：显式配置滚动条，保证未滚动时也清晰可见、可直接拖动 */
.sticky-x-track::-webkit-scrollbar {
  height: 10px;
}
.sticky-x-track::-webkit-scrollbar-track {
  background: rgba(255, 255, 255, 0.08);
  border-radius: 5px;
}
.sticky-x-track::-webkit-scrollbar-thumb {
  background: rgba(148, 163, 184, 0.55);
  border-radius: 5px;
}
.sticky-x-track::-webkit-scrollbar-thumb:hover {
  background: rgba(148, 163, 184, 0.85);
}

.sticky-x-spacer {
  height: 1px;
  pointer-events: none;
}

.sticky-x-arrow {
  width: 26px;
  height: 22px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 1px solid rgba(255, 255, 255, 0.1);
  border-radius: 6px;
  background: rgba(255, 255, 255, 0.06);
  color: var(--text-muted);
  font-size: 14px;
  line-height: 1;
  cursor: pointer;
  transition: background 0.15s ease, color 0.15s ease;
}
.sticky-x-arrow:hover:not(:disabled) {
  background: rgba(255, 255, 255, 0.14);
  color: var(--text-color);
}
.sticky-x-arrow:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

[data-theme="light"] .sticky-x-scrollbar {
  background: rgba(255, 255, 255, 0.85);
  border-color: rgba(15, 23, 42, 0.08);
  box-shadow: 0 6px 18px rgba(15, 23, 42, 0.12);
}
[data-theme="light"] .sticky-x-track {
  scrollbar-color: rgba(100, 116, 139, 0.45) rgba(15, 23, 42, 0.06);
}
[data-theme="light"] .sticky-x-track::-webkit-scrollbar-track {
  background: rgba(15, 23, 42, 0.06);
}
[data-theme="light"] .sticky-x-track::-webkit-scrollbar-thumb {
  background: rgba(100, 116, 139, 0.45);
}
[data-theme="light"] .sticky-x-track::-webkit-scrollbar-thumb:hover {
  background: rgba(100, 116, 139, 0.7);
}
[data-theme="light"] .sticky-x-arrow {
  border-color: rgba(15, 23, 42, 0.1);
  background: rgba(15, 23, 42, 0.04);
}
[data-theme="light"] .sticky-x-arrow:hover:not(:disabled) {
  background: rgba(15, 23, 42, 0.1);
  color: var(--text-color);
}

/* ══════════════════════════════════════════
   TABLE SUMMARY BAR — 表格底部轻盈汇总小计
   紧贴表格末行、与卡片底部圆角自然收口；浅灰微底 + 等宽数字
   ══════════════════════════════════════════ */
.table-summary-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  padding: 7px 14px;
  border-top: 1px solid rgba(255, 255, 255, 0.05);
  border-radius: 0 0 14px 14px;
  background: rgba(255, 255, 255, 0.025);
  font-size: 12px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}
.ts-item { display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }
.ts-sep {
  width: 1px;
  height: 12px;
  background: var(--border-color);
  opacity: 0.6;
  flex-shrink: 0;
}
.ts-num {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-weight: 600;
  color: var(--text-color);
  font-variant-numeric: tabular-nums;
}
.ts-sub { font-size: 11px; color: var(--text-muted); }
[data-theme="light"] .table-summary-bar {
  border-top-color: rgba(15, 23, 42, 0.06);
  background: rgba(15, 23, 42, 0.02);
}

/* ══════════════════════════════════════════
   CELL LAYOUTS
   ══════════════════════════════════════════ */
.mono-num {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 12.5px;
  font-variant-numeric: tabular-nums;
}

/* Stock */
.cell-stock { display: flex; flex-direction: column; align-items: flex-start; text-align: left; gap: 1px; padding-left: 4px; }
.stk-code {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 11px; font-weight: 500;
  color: var(--text-muted);
  letter-spacing: 0.02em;
}
.stk-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-color);
  letter-spacing: 0.01em;
}
/* 股票名直开明细：hover 主色 + 若隐若现的下划线，无需横跨屏幕点最右侧「明细」 */
.stk-clickable { cursor: pointer; transition: color 0.15s ease; }
.stk-clickable:hover {
  color: var(--primary-color);
  text-decoration: underline;
  text-decoration-color: rgba(37, 99, 235, 0.35);
  text-underline-offset: 2px;
}

/* Industry */
.cell-ind { display: flex; flex-direction: column; gap: 2px; }
.ind-top { display: flex; align-items: center; justify-content: space-between; }
.ind-bot { display: flex; align-items: center; justify-content: space-between; }
.ind-l1 { font-size: 12.5px; font-weight: 600; color: var(--text-color); }
/* 一级行业名点击聚焦同行业对比；当前筛选中的行业以主色轻提示 */
.ind-clickable { cursor: pointer; transition: color 0.15s ease; }
.ind-clickable:hover {
  color: var(--primary-color);
  text-decoration: underline;
  text-decoration-color: rgba(37, 99, 235, 0.35);
  text-underline-offset: 2px;
}
.ind-active { color: var(--primary-color); }
.ind-l2 { font-size: 11px; color: var(--text-muted); }
.cell-rise { display: flex; flex-direction: column; align-items: flex-end; gap: 1px; }
.rise-ref { font-size: 11px; color: var(--text-muted); font-variant-numeric: tabular-nums; }
/* 涨幅列去「圣诞树效应」：主数值平时沉稳中性，仅关键决策阈值点亮语义色 */
.rise-pct { font-weight: 600; color: var(--text-color); font-variant-numeric: tabular-nums; }
.rise-low  { color: var(--success-color); } /* ≤10%：处于低位区间 */
.rise-high { color: var(--danger-color); }  /* ≥100%：触及翻倍减半线 */
/* 「ⓘ 口径」紧凑提示按钮：替代原整行横幅，完整说明文字收进 tooltip */
.basis-info-btn {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  height: 24px;
  padding: 0 8px;
  border-radius: 7px;
  border: 1px solid var(--border-color);
  background: transparent;
  color: var(--text-muted);
  font-size: 11.5px;
  font-weight: 500;
  font-family: inherit;
  cursor: pointer;
  white-space: nowrap;
  transition: color 0.15s ease, background 0.15s ease;
}
.basis-info-btn:hover {
  color: var(--text-secondary);
  background: var(--card-bg-hover);
}
.ind-weight {
  font-size: 12.5px; font-weight: 600; padding: 1px 5px;
  border-radius: 4px;
  background: rgba(255,255,255,0.06);
  font-variant-numeric: tabular-nums;
}
.ind-weight-l2 { font-size: 10.5px; color: var(--text-muted); font-variant-numeric: tabular-nums; }
/* 与组合总览一致的一级行业三档配色：超配 >5%（红）/ 适中 3–5%（橙）/ 低配 ≤3%（绿） */
.ind-l1.ind-tier-over { color: var(--danger-color); }
.ind-weight.ind-tier-over { color: var(--danger-color); background: rgba(220, 38, 38, 0.08); }
.ind-l1.ind-tier-mid { color: var(--warning-color); }
.ind-weight.ind-tier-mid { color: var(--warning-color); background: rgba(217, 119, 6, 0.09); }
.ind-l1.ind-tier-low { color: var(--success-color); }
.ind-weight.ind-tier-low { color: var(--success-color); background: rgba(5, 150, 105, 0.08); }

/* Weight */
.cell-weight { display: flex; flex-direction: column; gap: 1px; align-items: flex-end; }
.w-actual { font-size: 13px; font-weight: 600; font-variant-numeric: tabular-nums; }
.w-target { font-size: 10.5px; color: var(--text-muted); font-variant-numeric: tabular-nums; }

/* Price */
.cell-price { display: flex; flex-direction: column; gap: 1px; align-items: flex-end; }
.p-val {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 13px; font-weight: 600;
  font-variant-numeric: tabular-nums;
  color: var(--text-color);
}
.p-chg { font-size: 11px; font-variant-numeric: tabular-nums; }

/* P&L */
.cell-pnl { display: flex; flex-direction: column; gap: 1px; align-items: flex-end; }
.pnl-amt {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 12.5px; font-weight: 700;
  font-variant-numeric: tabular-nums;
}
.pnl-pct { font-size: 11px; font-variant-numeric: tabular-nums; }


/* ══════════════════════════════════════════
   SCORE PILL (clean semantic flat badge)
   ══════════════════════════════════════════ */
.score-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 38px;
  padding: 2px 8px;
  border-radius: 6px;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 12.5px;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
  line-height: 1.3;
}
.score-high { color: var(--success-color); background: rgba(5, 150, 105, 0.10); }
.score-good { color: var(--primary-color); background: rgba(37, 99, 235, 0.10); }
.score-mid  { color: var(--warning-color); background: rgba(217, 119, 6, 0.11); }
.score-low  { color: var(--danger-color);  background: rgba(220, 38, 38, 0.10); }

/* ══════════════════════════════════════════
   SCORE RING (conic-gradient arc gauge)
   ══════════════════════════════════════════ */
.score-ring-wrap { display: flex; justify-content: center; align-items: center; }
.score-ring {
  --s: 0;
  --clr: rgba(255,255,255,0.15);
  --ring-track: rgba(255, 255, 255, 0.07);
  width: 36px; height: 36px;
  border-radius: 50%;
  background: conic-gradient(
    var(--clr) calc(var(--s) * 1%),
    var(--ring-track) 0
  );
  display: flex; align-items: center; justify-content: center;
  position: relative;
  transition: --s 0.4s ease;
}
.score-ring::before {
  content: '';
  position: absolute;
  inset: 5px;
  border-radius: 50%;
  /* 环心与表格卡片同色（两主题下 --card-bg 均为实色），嵌入卡片后不透底 */
  background: var(--card-bg);
}
.score-num {
  position: relative;
  z-index: 1;
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 10.5px;
  font-weight: 800;
  font-variant-numeric: tabular-nums;
  color: var(--text-color);
  letter-spacing: -0.02em;
}

/* ══════════════════════════════════════════
   WIN PROBABILITY BAR
   ══════════════════════════════════════════ */
.cell-prob { display: flex; flex-direction: column; align-items: center; gap: 3px; }
.prob-track {
  width: 56px; height: 3px;
  border-radius: 2px;
  background: rgba(255, 255, 255, 0.08);
  overflow: hidden;
}
.prob-fill {
  height: 100%;
  border-radius: 2px;
  transition: width 0.4s ease;
}
.prob-pct {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-size: 11px; font-weight: 700;
  font-variant-numeric: tabular-nums;
  color: var(--text-secondary);
}

/* ══════════════════════════════════════════
   SUGGESTION PILL
   ══════════════════════════════════════════ */
.pill {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 5px;
  font-size: 11.5px;
  font-weight: 700;
  letter-spacing: 0.02em;
}
.pill-buy  { background: rgba(48, 209, 88, 0.14); color: var(--success-color); }
.pill-sell { background: rgba(255, 69, 58, 0.14); color: var(--danger-color); }
.pill-hold { background: rgba(255, 214, 10, 0.12); color: var(--warning-color); }

/* ══════════════════════════════════════════
   MISC
   ══════════════════════════════════════════ */
.risk-badge {
  display: inline-block;
  padding: 1px 7px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 600;
  line-height: 18px;
}
.risk-badge--clickable { border: 0; cursor: pointer; font-family: inherit; transition: transform 0.12s ease, opacity 0.12s ease; }
.risk-badge--clickable:hover { transform: translateY(-1px); opacity: 0.9; }
.risk-empty-btn { border: 0; background: transparent; color: var(--text-muted); cursor: pointer; padding: 2px 6px; border-radius: 4px; font-family: inherit; }
.risk-empty-btn:hover { background: rgba(128, 128, 128, 0.14); color: var(--text-color); }
.risk-high   { background: rgba(255, 59, 48, 0.15); color: #ff3b30; }
.risk-medium { background: rgba(255, 149, 0, 0.15); color: #ff9500; }
.risk-low    { background: rgba(52, 199, 89, 0.15);  color: #34c759; }
.text-danger { color: var(--danger-color); }
.text-danger-bold { color: var(--danger-color); font-weight: 700; }
.text-success { color: var(--success-color); }
.text-muted { color: var(--text-muted); }
.text-red { color: var(--danger-color); font-weight: 700; }
.text-green { color: var(--success-color); font-weight: 700; }

.action-group { display: flex; align-items: center; justify-content: center; gap: 5px; }
.action-group :deep(.el-button) { margin: 0 !important; }
.action-group :deep(.el-button.is-circle) { width: 28px; height: 28px; padding: 0; }

.empty-tip { padding: 20px 0; }
.loading-area { padding: 40px; }

/* Light theme adjustments */
[data-theme="light"] .action-btn {
  background: rgba(15, 23, 42, 0.04);
  border-color: rgba(15, 23, 42, 0.08);
  color: var(--text-color);
}
[data-theme="light"] .action-btn:hover:not(:disabled) {
  background: rgba(15, 23, 42, 0.07);
}
/* 主次拉开在亮色下同样成立：买入保持主色实心、卖出保持柔和描边 */
[data-theme="light"] .action-btn--buy {
  background: var(--primary-color);
  border-color: transparent;
  color: #fff;
}
[data-theme="light"] .action-btn--buy:hover:not(:disabled) {
  background: var(--primary-hover);
}
[data-theme="light"] .action-btn--sell {
  background: transparent;
  border-color: rgba(15, 23, 42, 0.18);
  color: var(--text-color);
}
[data-theme="light"] .action-btn--sell:hover:not(:disabled) {
  background: #eef2f7;
}
[data-theme="light"] .action-divider {
  background: rgba(0, 0, 0, 0.10);
}
[data-theme="light"] .delete-warning {
  background: rgba(255, 204, 0, 0.06);
  border-color: rgba(255, 204, 0, 0.18);
}
[data-theme="light"] .account-pill {
  background: rgba(0, 0, 0, 0.04);
  border-color: rgba(0, 0, 0, 0.08);
}
[data-theme="light"] .search-input {
  background: rgba(0, 0, 0, 0.03);
  border-color: rgba(0, 0, 0, 0.08);
}
[data-theme="light"] .search-input:focus {
  background: rgba(37, 99, 235, 0.04);
  border-color: rgba(37, 99, 235, 0.35);
}
[data-theme="light"] .search-kbd {
  background: rgba(15, 23, 42, 0.04);
  border-color: rgba(15, 23, 42, 0.10);
}
/* 白色轨道在纯白卡片上不可见：亮色下改用深色细轨 */
[data-theme="light"] .score-ring { --ring-track: rgba(15, 23, 42, 0.08); }
[data-theme="light"] .prob-track { background: rgba(15, 23, 42, 0.10); }
[data-theme="light"] .holdings-table :deep(.el-table__body tr:hover td.el-table__cell) {
  background: rgba(15, 23, 42, 0.03) !important;
}

/* 固定「股票」列亮色实底（置于通用 hover/th 规则之后，同权重按源码顺序覆盖） */
[data-theme="light"] .holdings-table :deep(th.el-table-fixed-column--left) {
  background: var(--card-bg) !important;
}
[data-theme="light"] .holdings-table :deep(td.el-table-fixed-column--left) {
  background: #ffffff;
}
[data-theme="light"] .holdings-table :deep(.el-table__body tr:hover td.el-table-fixed-column--left) {
  background: #fafafa !important;
}
[data-theme="light"] .holdings-table :deep(td.el-table-fixed-column--left)::after,
[data-theme="light"] .holdings-table :deep(th.el-table-fixed-column--left)::after {
  background: linear-gradient(to right, rgba(15, 23, 42, 0.10), rgba(15, 23, 42, 0));
}

/* PE_TTM 亏损语义小标签：柔和橙底，一眼可辨且不刺眼 */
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

/* 已有数据时切账户的轻量刷新提示（替代大面积遮罩） */
.refresh-hint {
  margin: 0 0 8px;
  font-size: 12px;
  color: var(--text-muted);
}

</style>

<style>
/* 「ⓘ 口径」tooltip 弹层挂在 body 下，需非 scoped 样式限制宽度 */
.basis-tip-popper {
  max-width: 420px;
  line-height: 1.65;
}
</style>
