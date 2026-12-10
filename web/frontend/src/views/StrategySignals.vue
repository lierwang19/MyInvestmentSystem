<template>
  <div class="ss-page">
    <!-- ── 顶部控制带：大数巡检参数 + 操作按钮 ── -->
    <div class="ss-topbar">
      <div class="ss-topbar-left">
        <div class="ss-param-group">
          <span class="ss-param-lbl">单行业上限</span>
          <el-select v-model="params.max_industry_pct" size="small" style="width: 102px" @change="runInspect">
            <el-option :value="null" label="策略默认" />
            <el-option :value="3" label="3%" />
            <el-option :value="5" label="5%" />
            <el-option :value="6" label="6%" />
          </el-select>
        </div>

        <div class="ss-param-group">
          <span class="ss-param-lbl">总仓位上限</span>
          <el-select v-model="params.max_total_pos_pct" size="small" style="width: 108px" @change="runInspect">
            <el-option :value="null" label="策略默认" />
            <el-option :value="66.7" label="2/3 (66.7%)" />
            <el-option :value="80" label="80%" />
            <el-option :value="90" label="90%" />
            <el-option :value="95" label="95%" />
          </el-select>
        </div>

        <div class="ss-param-group">
          <span class="ss-param-lbl">建仓 ROE</span>
          <el-select v-model="params.min_roe_buy" size="small" style="width: 82px" @change="runInspect">
            <el-option :value="0" label="不限" />
            <el-option :value="8" label="≥ 8%" />
            <el-option :value="10" label="≥ 10%" />
            <el-option :value="12" label="≥ 12%" />
          </el-select>
        </div>

        <div class="ss-param-group">
          <span class="ss-param-lbl">补仓守卫</span>
          <el-select v-model="params.min_roe_add" size="small" style="width: 82px" @change="runInspect">
            <el-option :value="0" label="不限" />
            <el-option :value="6" label="≥ 6%" />
            <el-option :value="8" label="≥ 8%" />
            <el-option :value="10" label="≥ 10%" />
          </el-select>
        </div>

        <span v-if="inspection?.inspected_at" class="ss-ctx-chip">
          巡检于 {{ inspection.inspected_at }} · 生效上限 {{ effectiveMaxIndPct }}% / {{ effectiveMaxTotalPct }}%
        </span>
      </div>

      <div class="ss-topbar-right">
        <el-button size="small" plain @click="$router.push('/strategy/config')">
          <el-icon><Setting /></el-icon> 策略规则
        </el-button>
        <el-button size="small" :loading="loading" @click="runInspect">
          <el-icon><Refresh /></el-icon> 重新巡检
        </el-button>
        <el-button
          type="primary"
          size="small"
          :disabled="!aiCurrentRunning && (!inspectionMatchesCurrent || loading)"
          @click="runAiDiagnosis(false)"
        >
          <el-icon v-if="aiCurrentRunning" class="is-loading"><Loading /></el-icon>
          <el-icon v-else><MagicStick /></el-icon>
          {{ aiCurrentRunning ? `AI 诊断中${aiElapsedSec > 0 ? ` (${aiElapsedSec}s)` : '…'}` : 'AI 深度诊断' }}
        </el-button>
      </div>
    </div>

    <!-- ── 空账户提示 ── -->
    <EmptyState
      v-if="!currentAccountId"
      title="请先在顶部栏选择一个账户"
      desc="「操作建议」将基于当前选中账户的真实持仓、现金余额与最新全市场整体 PB 执行 4 步大数巡检"
    />

    <template v-else>
      <!-- ── 4 列核心 KPI 概览卡 ── -->
      <div class="ss-grid-4" v-loading="loading && !inspection">
        <article class="dcs-kpi-card">
          <div class="dcs-kpi-head">
            <span class="dcs-kpi-label">大盘 PB 与目标仓位</span>
            <span class="dcs-pill" :class="ov?.market_halted ? 'pill-sell' : 'pill-ok'">
              {{ ov?.market_halted ? '暂停买入' : '可配置' }}
            </span>
          </div>
          <div class="dcs-kpi-primary mono">
            {{ ov?.market_pb != null ? ov.market_pb.toFixed(2) : '—' }}
            <small>PB · 目标 {{ ov?.target_pos_pct != null ? `${ov.target_pos_pct}%` : '—' }}</small>
          </div>
          <p class="dcs-kpi-foot mono">
            当前仓位 <b>{{ ov?.actual_pos_pct ?? 0 }}%</b> · 场内现金 ¥{{ fmtNum(ov?.cash_balance) }}<template v-if="Number(ov?.reserve_cash || 0) > 0"> · 备用金 ¥{{ fmtNum(ov?.reserve_cash) }}</template> · 可新增 ¥{{ fmtNum(ov?.deployable_cash) }}<template v-if="Number(ov?.need_transfer_cash || 0) > 0">（需转入 ¥{{ fmtNum(ov?.need_transfer_cash) }}）</template>
          </p>
        </article>

        <article class="dcs-kpi-card kpi-sell">
          <div class="dcs-kpi-head">
            <span class="dcs-kpi-label">卖出减半 / 超配预警</span>
            <span class="dcs-pill pill-sell">优先检查</span>
          </div>
          <div class="dcs-kpi-primary mono text-sell">
            {{ sellList.length }} <small>只减半</small>
            <span class="kpi-sep">/</span>
            {{ overweightList.length }} <small>行业超配</small>
          </div>
          <p class="dcs-kpi-foot mono">
            预计减半回笼 ¥{{ fmtNum(totalSellAmt) }} · 单行业上限 {{ effectiveMaxIndPct }}%<template v-if="inspection?.params?.reinvest_sell_proceeds && Number(ov?.conditional_reinvest_budget || 0) > 0"> · 成交后条件可再配置 ¥{{ fmtNum(ov?.conditional_reinvest_budget) }}</template>
          </p>
        </article>

        <article class="dcs-kpi-card kpi-buy">
          <div class="dcs-kpi-head">
            <span class="dcs-kpi-label">下跌补仓 / 新行业建仓</span>
            <span class="dcs-pill pill-buy">ROE 过滤</span>
          </div>
          <div class="dcs-kpi-primary mono text-buy">
            {{ addList.length }} <small>补仓</small>
            <span class="kpi-sep">/</span>
            {{ newBuyList.length }} <small>新建</small>
          </div>
          <p class="dcs-kpi-foot mono">
            拟补仓 ¥{{ fmtNum(totalAddAmt) }} · 拟新建 ¥{{ fmtNum(totalNewBuyAmt) }}
          </p>
        </article>

        <article class="dcs-kpi-card kpi-blocked">
          <div class="dcs-kpi-head">
            <span class="dcs-kpi-label">持仓质量与冻结守卫</span>
            <span class="dcs-pill pill-warn">不止损</span>
          </div>
          <div class="dcs-kpi-primary mono">
            {{ ov?.roe_median != null ? `${ov.roe_median}%` : '—' }} <small>ROE中位数</small>
          </div>
          <p class="dcs-kpi-foot">
            持股 {{ ov?.holding_count ?? 0 }}<template v-if="ov?.min_portfolio_count != null">/{{ ov.min_portfolio_count }}</template> 只<template v-if="Number(ov?.portfolio_count_gap || 0) > 0">（缺口 {{ ov.portfolio_count_gap }} 只）</template>（{{ ov?.covered_l1_count ?? 0 }} 行业）· 亏损 {{ ov?.loss_holding_count ?? 0 }} · 冻结 {{ frozenList.length }}<template v-if="pendingList.length > 0"> · 待核实 {{ pendingList.length }}</template>
          </p>
        </article>
      </div>

      <!-- ── 整体 PB 过期告警 ── -->
      <el-alert
        v-if="ov?.market_pb_stale"
        type="warning"
        show-icon
        :closable="false"
        title="全市场整体 PB 尚未跟上最新行情/财务输入，已暂停生成新增买入额度（仅展示卖出与冻结守卫）"
        :description="(ov?.market_pb_warnings || []).join('；')"
      />

      <!-- ── 巡检请求失败 / 旧快照提示 ── -->
      <el-alert
        v-if="inspectError"
        type="error"
        show-icon
        :closable="false"
        :title="`大数巡检刷新失败：${inspectError}`"
      >
        <template #default>
          <el-button link type="primary" size="small" @click="runInspect">重试巡检</el-button>
        </template>
      </el-alert>
      <el-alert
        v-else-if="inspection && (inspectionParamsMismatch || inspectionDataStale)"
        type="warning"
        show-icon
        :closable="false"
        title="当前下方展示的是上一轮巡检快照，正在按最新参数/持仓/策略规则重新巡检…"
      />

      <!-- ── AI 深度诊断卡片（按需展示，严格只读，后台持续运行不中断） ── -->
      <AiDiagnosisPanel
        title="账户深度巡检与基本面排雷报告"
        :drawer-title="`账户 ${aiTask.accountId || currentAccountId} 深度巡检诊断报告`"
        :visible="aiTask.visible"
        :loading="aiLoading"
        :elapsed-sec="aiElapsedSec"
        :context-label="aiTask.contextLabel"
        :context-stale="aiContextStale"
        :expired="aiDiagStore.isExpired(aiTask)"
        :error="aiTask.error"
        loading-text="正在基于精确巡检快照生成诊断报告与基本面排雷提示，请稍候（通常需 30–90 秒）"
        :result="aiTask.result"
        :export-prefix="`大数巡检诊断_${aiTask.accountId || currentAccountId || 'account'}`"
        id-prefix="ss-ai"
        @close="aiDiagStore.collapse('strategy_signals', currentAccountId, aiContextKey)"
        @rerun="runAiDiagnosis(true)"
      />

      <!-- ── 主巡检工作区（5 个决策 Tab） ── -->
      <div class="ss-main-card" v-loading="loading">
        <div class="ss-card-toolbar">
          <div class="ui-seg" role="tablist">
            <button type="button" class="ui-seg-item" :class="{ 'is-active': activeTab === 'sell' }" @click="activeTab = 'sell'">
              卖出减半 <span class="tab-badge badge-sell">{{ sellList.length }}</span>
            </button>
            <button type="button" class="ui-seg-item" :class="{ 'is-active': activeTab === 'add' }" @click="activeTab = 'add'">
              下跌补仓 <span class="tab-badge badge-buy">{{ addList.length }}</span>
            </button>
            <button type="button" class="ui-seg-item" :class="{ 'is-active': activeTab === 'new_buy' }" @click="activeTab = 'new_buy'">
              新行业建仓 <span class="tab-badge badge-buy">{{ newBuyList.length }}</span>
            </button>
            <button type="button" class="ui-seg-item" :class="{ 'is-active': activeTab === 'frozen' }" @click="activeTab = 'frozen'">
              冻结补仓·观望 <span class="tab-badge badge-warn">{{ frozenList.length }}</span>
            </button>
            <button type="button" class="ui-seg-item" :class="{ 'is-active': activeTab === 'overweight' }" @click="activeTab = 'overweight'">
              行业超配预警 <span class="tab-badge badge-warn">{{ overweightList.length }}</span>
            </button>
            <button type="button" class="ui-seg-item" :class="{ 'is-active': activeTab === 'pending' }" @click="activeTab = 'pending'">
              待核实 <span class="tab-badge badge-warn">{{ pendingList.length }}</span>
            </button>
          </div>
        </div>

        <!-- Tab 1: 卖出减半 -->
        <div v-if="activeTab === 'sell'">
          <el-table :data="sortedSellList" border stripe empty-text="当前暂无触发 1 年低点 +100% 减半线的持仓" @sort-change="onTabSort('sell', $event)">
            <el-table-column prop="name" label="股票" min-width="140" sortable="custom">
              <template #default="{ row }">
                <div class="stk-cell stk-clickable" title="点击打开 K线 · RPS · PB 投研工作台" @click.stop="openWorkspace(row, sortedSellList)">
                  <b>{{ row.name }}</b>
                  <span class="stk-code">{{ row.ts_code }}</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column prop="industry_l1" label="一级行业" width="108" sortable="custom">
              <template #default="{ row }">
                <span v-if="row.industry_l1" class="ind-link" title="点击跳转到持仓分析并筛选该行业" @click.stop="goHoldingsIndustry(row.industry_l1)">{{ row.industry_l1 }}</span>
                <span v-else class="text-muted">—</span>
              </template>
            </el-table-column>
            <el-table-column prop="stage_label" label="阶段" width="124" align="center" sortable="custom">
              <template #default="{ row }">
                <span class="stage-pill">{{ row.stage_label }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="rise_from_1y_low_pct" label="距1年低点" width="112" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono text-sell">+{{ row.rise_from_1y_low_pct.toFixed(1) }}%</span>
              </template>
            </el-table-column>
            <el-table-column prop="price" label="现价" width="88" align="right" sortable="custom">
              <template #default="{ row }"><span class="mono">{{ row.price.toFixed(2) }}</span></template>
            </el-table-column>
            <el-table-column prop="pb" label="PB / PE" width="112" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono">{{ fmtDec(row.pb, 2) }} / {{ fmtDec(row.pe, 1) }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="roe_ttm" label="ROE" width="84" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono" :style="roeStyle(row.roe_ttm)">{{ row.roe_ttm != null ? `${Number(row.roe_ttm).toFixed(1)}%` : '—' }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="estimated_amount" label="建议减半" width="124" align="right" sortable="custom">
              <template #default="{ row }">
                <div class="mono text-sell"><b>{{ row.suggested_shares.toLocaleString() }} 股</b></div>
                <div class="sub-amt mono">约 ¥{{ fmtNum(row.estimated_amount) }}</div>
              </template>
            </el-table-column>
            <el-table-column prop="reason" label="依据" min-width="220" />
          </el-table>
        </div>

        <!-- Tab 2: 下跌补仓 -->
        <div v-else-if="activeTab === 'add'">
          <el-table :data="sortedAddList" border stripe empty-text="当前暂无同时满足下跌档位、ROE守卫与行业限额的补仓标的" @sort-change="onTabSort('add', $event)">
            <el-table-column prop="name" label="股票" min-width="140" sortable="custom">
              <template #default="{ row }">
                <div class="stk-cell stk-clickable" title="点击打开 K线 · RPS · PB 投研工作台" @click.stop="openWorkspace(row, sortedAddList)">
                  <b>{{ row.name }}</b>
                  <span class="stk-code">{{ row.ts_code }}</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column prop="industry_l1" label="一级行业" width="108" sortable="custom">
              <template #default="{ row }">
                <span v-if="row.industry_l1" class="ind-link" title="点击跳转到持仓分析并筛选该行业" @click.stop="goHoldingsIndustry(row.industry_l1)">{{ row.industry_l1 }}</span>
                <span v-else class="text-muted">—</span>
              </template>
            </el-table-column>
            <el-table-column prop="price" label="现价 / 上次买价" width="136" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono">{{ row.price.toFixed(2) }} / {{ row.last_buy_price.toFixed(2) }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="drop_pct" label="跌幅" width="96" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono text-buy">-{{ row.drop_pct.toFixed(1) }}%</span>
              </template>
            </el-table-column>
            <el-table-column prop="pb" label="PB / PE" width="112" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono">{{ fmtDec(row.pb, 2) }} / {{ fmtDec(row.pe, 1) }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="roe_ttm" label="ROE" width="84" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono" :style="roeStyle(row.roe_ttm)">{{ row.roe_ttm != null ? `${Number(row.roe_ttm).toFixed(1)}%` : '—' }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="industry_actual_pct" label="行业占比" width="100" align="right" sortable="custom">
              <template #default="{ row }"><span class="mono">{{ row.industry_actual_pct.toFixed(1) }}%</span></template>
            </el-table-column>
            <el-table-column prop="estimated_amount" label="建议补仓" width="124" align="right" sortable="custom">
              <template #default="{ row }">
                <div class="mono text-buy"><b>{{ row.suggested_shares.toLocaleString() }} 股</b></div>
                <div class="sub-amt mono">约 ¥{{ fmtNum(row.estimated_amount) }}</div>
              </template>
            </el-table-column>
            <el-table-column prop="reason" label="依据" min-width="220" />
          </el-table>
        </div>

        <!-- Tab 3: 新行业建仓 -->
        <div v-else-if="activeTab === 'new_buy'">
          <el-table :data="sortedNewBuyList" border stripe :empty-text="ov?.deployable_cash < 2000 ? '当前账户仓位已接近或达到大盘 PB 目标上限，暂停新增建仓' : '当前暂无符合 ROE 门槛的空缺/低配行业候选'" @sort-change="onTabSort('new_buy', $event)">
            <el-table-column prop="name" label="股票" min-width="140" sortable="custom">
              <template #default="{ row }">
                <div class="stk-cell stk-clickable" title="点击打开 K线 · RPS · PB 投研工作台" @click.stop="openWorkspace(row, sortedNewBuyList)">
                  <b>{{ row.name }}</b>
                  <span class="stk-code">{{ row.ts_code }}</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column prop="industry_l1" label="一级行业" width="108" sortable="custom">
              <template #default="{ row }">
                <span v-if="row.industry_l1" class="ind-link" title="点击跳转到持仓分析并筛选该行业" @click.stop="goHoldingsIndustry(row.industry_l1)">{{ row.industry_l1 }}</span>
                <span v-else class="text-muted">—</span>
              </template>
            </el-table-column>
            <el-table-column prop="score" label="大数分" width="88" align="center" sortable="custom">
              <template #default="{ row }">
                <span class="score-badge">{{ row.score != null ? Math.round(row.score) : '—' }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="price" label="现价" width="88" align="right" sortable="custom">
              <template #default="{ row }"><span class="mono">{{ row.price.toFixed(2) }}</span></template>
            </el-table-column>
            <el-table-column prop="pb" label="PB / PE" width="112" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono">{{ fmtDec(row.pb, 2) }} / {{ fmtDec(row.pe, 1) }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="roe_ttm" label="ROE" width="84" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono" :style="roeStyle(row.roe_ttm)">{{ row.roe_ttm != null ? `${Number(row.roe_ttm).toFixed(1)}%` : '—' }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="industry_actual_pct" label="现行业占比" width="112" align="right" sortable="custom">
              <template #default="{ row }"><span class="mono">{{ row.industry_actual_pct.toFixed(1) }}%</span></template>
            </el-table-column>
            <el-table-column prop="estimated_amount" label="建议首仓" width="124" align="right" sortable="custom">
              <template #default="{ row }">
                <div class="mono text-buy"><b>{{ row.suggested_shares.toLocaleString() }} 股</b></div>
                <div class="sub-amt mono">约 ¥{{ fmtNum(row.estimated_amount) }}</div>
              </template>
            </el-table-column>
            <el-table-column prop="reason" label="依据" min-width="230" />
          </el-table>
        </div>

        <!-- Tab 4: 冻结补仓·持有观望 -->
        <div v-else-if="activeTab === 'frozen'">
          <el-table :data="sortedFrozenList" border stripe empty-text="当前没有被冻结补仓的低效或亏损持仓" @sort-change="onTabSort('frozen', $event)">
            <el-table-column prop="name" label="股票" min-width="140" sortable="custom">
              <template #default="{ row }">
                <div class="stk-cell stk-clickable" title="点击打开 K线 · RPS · PB 投研工作台" @click.stop="openWorkspace(row, sortedFrozenList)">
                  <b>{{ row.name }}</b>
                  <span class="stk-code">{{ row.ts_code }}</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column prop="industry_l1" label="一级行业" width="108" sortable="custom">
              <template #default="{ row }">
                <span v-if="row.industry_l1" class="ind-link" title="点击跳转到持仓分析并筛选该行业" @click.stop="goHoldingsIndustry(row.industry_l1)">{{ row.industry_l1 }}</span>
                <span v-else class="text-muted">—</span>
              </template>
            </el-table-column>
            <el-table-column prop="market_value" label="市值" width="104" align="right" sortable="custom">
              <template #default="{ row }"><span class="mono">¥{{ fmtNum(row.market_value) }}</span></template>
            </el-table-column>
            <el-table-column prop="profit_pct" label="盈亏%" width="96" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono" :class="(row.profit_pct ?? 0) >= 0 ? 'pnl-pos' : 'pnl-neg'">
                  {{ row.profit_pct != null ? `${row.profit_pct > 0 ? '+' : ''}${Number(row.profit_pct).toFixed(1)}%` : '—' }}
                </span>
              </template>
            </el-table-column>
            <el-table-column prop="pb" label="PB / PE" width="116" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono">{{ fmtDec(row.pb, 2) }} / {{ row.pe_is_loss ? '亏损' : fmtDec(row.pe, 1) }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="roe_ttm" label="ROE" width="84" align="right" sortable="custom">
              <template #default="{ row }">
                <span class="mono" :style="roeStyle(row.roe_ttm)">{{ row.roe_ttm != null ? `${Number(row.roe_ttm).toFixed(1)}%` : '—' }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="reason" label="冻结原因（大数纪律：不割肉，但不再追加新资金）" min-width="280" />
          </el-table>
        </div>

        <!-- Tab 5: 行业超配预警 -->
        <div v-else-if="activeTab === 'overweight'">
          <el-table :data="sortedOverweightList" border stripe empty-text="所有一级行业占比均在设定上限以内，分散度良好" @sort-change="onTabSort('overweight', $event)">
            <el-table-column prop="industry_l1" label="超配一级行业" width="140" sortable="custom">
              <template #default="{ row }">
                <span v-if="row.industry_l1" class="ind-link" title="点击跳转到持仓分析并筛选该行业" @click.stop="goHoldingsIndustry(row.industry_l1)">{{ row.industry_l1 }}</span>
                <span v-else class="text-muted">—</span>
              </template>
            </el-table-column>
            <el-table-column prop="actual_pct" label="当前占比" width="108" align="right" sortable="custom">
              <template #default="{ row }"><span class="mono text-sell"><b>{{ row.actual_pct.toFixed(2) }}%</b></span></template>
            </el-table-column>
            <el-table-column prop="cap_pct" label="设定上限" width="98" align="right" sortable="custom">
              <template #default="{ row }"><span class="mono">{{ row.cap_pct }}%</span></template>
            </el-table-column>
            <el-table-column prop="excess_pct" label="超配幅度" width="108" align="right" sortable="custom">
              <template #default="{ row }"><span class="mono text-warn">+{{ row.excess_pct.toFixed(2) }}%</span></template>
            </el-table-column>
            <el-table-column prop="market_value" label="持仓市值" width="118" align="right" sortable="custom">
              <template #default="{ row }"><span class="mono">¥{{ fmtNum(row.market_value) }}</span></template>
            </el-table-column>
            <el-table-column prop="stock_count" label="持股数" width="90" align="center" sortable="custom" />
            <el-table-column label="主要持仓" min-width="240">
              <template #default="{ row }">{{ (row.top_stocks || []).join('、') }}</template>
            </el-table-column>
          </el-table>
        </div>

        <!-- Tab 6: 待核实标的 -->
        <div v-else>
          <el-table :data="sortedPendingList" border stripe empty-text="当前暂无需要人工核实数据或口径的标的" @sort-change="onTabSort('pending', $event)">
            <el-table-column prop="name" label="股票" min-width="140" sortable="custom">
              <template #default="{ row }">
                <div class="stk-cell stk-clickable" title="点击打开 K线 · RPS · PB 投研工作台" @click.stop="openWorkspace(row, sortedPendingList)">
                  <b>{{ row.name || row.ts_code }}</b>
                  <span class="stk-code">{{ row.ts_code }}</span>
                </div>
              </template>
            </el-table-column>
            <el-table-column prop="industry_l1" label="一级行业" width="112" sortable="custom">
              <template #default="{ row }">
                <span v-if="row.industry_l1" class="ind-link" title="点击跳转到持仓分析并筛选该行业" @click.stop="goHoldingsIndustry(row.industry_l1)">{{ row.industry_l1 }}</span>
                <span v-else class="text-muted">—</span>
              </template>
            </el-table-column>
            <el-table-column prop="stage" label="待核实环节" width="144" align="center" sortable="custom">
              <template #default="{ row }">
                <span class="stage-pill">{{ formatPendingStage(row.stage) }}</span>
              </template>
            </el-table-column>
            <el-table-column prop="reason" label="待核实原因（数据缺失/口径待确认，暂不生成自动操作建议）" min-width="300" />
          </el-table>
        </div>
      </div>

      <!-- ── 个股投研工作台抽屉（K线 · RPS · PB 三图联动 + 决策买量 + ↑/↓切股） ── -->
      <StockWorkspaceDrawer
        v-model:visible="drawerVisible"
        context="stock_pool"
        :stock="activeStock"
        :stock-list="drawerStockList"
        :account-name="currentAccount?.name || ''"
        :total-assets="ov?.effective_total_assets || ov?.total_assets || 0"
        :cash-balance="(ov?.cash_balance || 0) + (ov?.reserve_cash || 0)"
        :holdings="accountHoldings"
        :max-industry-pct="effectiveMaxIndPct"
        :max-stock-pct="effectiveMaxIndPct"
        @select-stock="(row) => { activeStock = row }"
        @trade-success="handleDrawerTradeSuccess"
      />
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onActivated, onDeactivated, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { Loading, MagicStick, Refresh, Setting } from '@element-plus/icons-vue'
import AiDiagnosisPanel from '../components/AiDiagnosisPanel.vue'
import EmptyState from '../components/EmptyState.vue'
import StockWorkspaceDrawer from '../components/StockWorkspaceDrawer.vue'
import { useAccountStore } from '../stores/account'
import { useAiDiagnosisStore } from '../stores/aiDiagnosis'
import { strategyService } from '../services/strategy'
import { holdingsService, notifyHoldingsChanged, getAccountRevision, strategyRevision } from '../services/holdings'

defineOptions({ name: 'StrategySignals' })

const router = useRouter()
const accountStore = useAccountStore()
const aiDiagStore = useAiDiagnosisStore()
const currentAccountId = computed(() => accountStore.currentAccountId)
const currentAccount = computed(() => accountStore.currentAccount)

const drawerVisible = ref(false)
const activeStock = ref<any>(null)
const drawerStockList = ref<any[]>([])
const accountHoldings = ref<any[]>([])

function openWorkspace(row: any, list: any[]) {
  activeStock.value = { ...row, latest: row.price ?? row.latest }
  drawerStockList.value = list.map((item) => ({ ...item, latest: item.price ?? item.latest }))
  drawerVisible.value = true
}

function goHoldingsIndustry(industryL1: string) {
  if (!industryL1) return
  router.push({ path: '/holdings', query: { l1_industry: industryL1 } })
}

async function loadAccountHoldings(force = false) {
  const accId = currentAccountId.value
  const reqId = ++holdingsReqId
  if (!accId) {
    accountHoldings.value = []
    return
  }
  try {
    const res = await holdingsService.analyzeHoldings(accId, { force })
    if (reqId !== holdingsReqId || accId !== currentAccountId.value) return
    const raw = res.data?.holdings || res.data?.data || []
    const totalAssets = Number(res.data?.effective_total_assets ?? res.data?.total_assets ?? 0)
    accountHoldings.value = raw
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
          profit: h.profit != null ? Number(h.profit) : undefined,
          profit_pct: h.profit_pct != null ? Number(h.profit_pct) : undefined,
          industry_l1: h.industry_l1 || h.tdx_l1 || undefined,
          industry: h.industry || undefined,
        }
      })
  } catch {
    if (reqId !== holdingsReqId || accId !== currentAccountId.value) return
    accountHoldings.value = []
  }
}

function handleDrawerTradeSuccess(affectedAccountId?: unknown) {
  const cur = currentAccountId.value
  const affected = (typeof affectedAccountId === 'string' && affectedAccountId) || cur
  if (affected) notifyHoldingsChanged(affected)
  if (affected === cur) syncIfNeeded(true)
}

const params = reactive<{
  max_industry_pct: number | null
  max_total_pos_pct: number | null
  min_roe_buy: number
  min_roe_add: number
}>({
  max_industry_pct: null,
  max_total_pos_pct: null,
  min_roe_buy: 10,
  min_roe_add: 8,
})

const loading = ref(false)
const inspection = ref<any>(null)
const inspectedAccountId = ref('')
const inspectedParamsKey = ref('')
const inspectedHoldingsRev = ref(-1)
const inspectedStrategyRev = ref(-1)
const inspectError = ref('')
const activeTab = ref<'sell' | 'add' | 'new_buy' | 'frozen' | 'overweight' | 'pending'>('sell')

const aiTask = computed(() => aiDiagStore.getTask('strategy_signals', currentAccountId.value, aiContextKey.value))
const aiLoading = computed(() => aiTask.value.status === 'running')
const aiCurrentRunning = computed(() => aiLoading.value && aiTask.value.contextKey === aiContextKey.value)
const aiElapsedSec = computed(() => aiDiagStore.getElapsedSec('strategy_signals', currentAccountId.value, aiContextKey.value))
const isRouteActive = ref(true)
let inspectReqId = 0
let holdingsReqId = 0
let lastSyncedAccountId = ''
let lastSyncedHoldingsRev = -1
let lastSyncedStrategyRev = -1

function serializeInspectParams(p: {
  max_industry_pct: number | null
  max_total_pos_pct: number | null
  min_roe_buy: number
  min_roe_add: number
}): string {
  return JSON.stringify({
    max_industry_pct: p.max_industry_pct ?? null,
    max_total_pos_pct: p.max_total_pos_pct ?? null,
    min_roe_buy: Number(p.min_roe_buy ?? 0),
    min_roe_add: Number(p.min_roe_add ?? 0),
  })
}

const currentParamsKey = computed(() => serializeInspectParams(params))
const currentHoldingsRev = computed(() => getAccountRevision(currentAccountId.value || ''))
const inspectionParamsMismatch = computed(() =>
  Boolean(inspection.value && inspectedParamsKey.value !== currentParamsKey.value),
)
const inspectionDataStale = computed(() =>
  Boolean(
    inspection.value &&
      (inspectedAccountId.value !== (currentAccountId.value || '') ||
        inspectedHoldingsRev.value !== currentHoldingsRev.value ||
        inspectedStrategyRev.value !== strategyRevision.value),
  ),
)
const inspectionMatchesCurrent = computed(() =>
  Boolean(inspection.value && !inspectionParamsMismatch.value && !inspectionDataStale.value && !inspectError.value),
)

const effectiveMaxIndPct = computed(() => Number(inspection.value?.params?.max_industry_pct ?? params.max_industry_pct ?? 5))
const effectiveMaxTotalPct = computed(() => Number(inspection.value?.params?.max_total_pos_pct ?? params.max_total_pos_pct ?? 90))

const ov = computed(() => inspection.value?.overview || null)
const sellList = computed<any[]>(() => inspection.value?.sell_candidates || [])
const overweightList = computed<any[]>(() => inspection.value?.overweight_industries || [])
const addList = computed<any[]>(() => inspection.value?.add_candidates || [])
const frozenList = computed<any[]>(() => inspection.value?.frozen_holdings || [])
const newBuyList = computed<any[]>(() => inspection.value?.new_buy_candidates || [])
const pendingList = computed<any[]>(() => inspection.value?.pending_verification || [])

type TabKey = 'sell' | 'add' | 'new_buy' | 'frozen' | 'overweight' | 'pending'
type SortState = { prop: string; order: 'ascending' | 'descending' } | null
const tabSorts = reactive<Record<TabKey, SortState>>({
  sell: null,
  add: null,
  new_buy: null,
  frozen: null,
  overweight: null,
  pending: null,
})

const PENDING_STAGE_LABELS: Record<string, string> = {
  sell_from_buy_pb: '止盈·缺首买PB',
  sell_from_1y_low: '止盈·缺1年低点',
  add_valuation: '补仓·估值待核实',
  new_buy_price_freshness: '首仓·行情日期',
  new_buy_valuation_freshness: '首仓·估值日期',
  new_buy_valuation_signature: '首仓·正式验签',
  new_buy_score_unavailable: '首仓·复算评分',
  new_buy_no_chase: '首仓·不追涨依据',
}

function formatPendingStage(stage?: string): string {
  if (!stage) return '待核实'
  return PENDING_STAGE_LABELS[stage] || stage
}

function onTabSort(tab: TabKey, payload: { prop?: string; order?: 'ascending' | 'descending' | null }) {
  tabSorts[tab] = payload.prop && payload.order ? { prop: payload.prop, order: payload.order } : null
}

function sortRows(rows: any[], state: SortState): any[] {
  if (!state) return rows
  const { prop, order } = state
  const dir = order === 'ascending' ? 1 : -1
  return [...rows].sort((a, b) => {
    const va = a?.[prop]
    const vb = b?.[prop]
    const aNull = va == null || va === ''
    const bNull = vb == null || vb === ''
    if (aNull && bNull) return 0
    if (aNull) return 1
    if (bNull) return -1
    if (typeof va === 'number' && typeof vb === 'number') {
      return (va - vb) * dir
    }
    return String(va).localeCompare(String(vb), 'zh-CN') * dir
  })
}

const sortedSellList = computed(() => sortRows(sellList.value, tabSorts.sell))
const sortedAddList = computed(() => sortRows(addList.value, tabSorts.add))
const sortedNewBuyList = computed(() => sortRows(newBuyList.value, tabSorts.new_buy))
const sortedFrozenList = computed(() => sortRows(frozenList.value, tabSorts.frozen))
const sortedOverweightList = computed(() => sortRows(overweightList.value, tabSorts.overweight))
const sortedPendingList = computed(() => sortRows(pendingList.value, tabSorts.pending))

const totalSellAmt = computed(() => sellList.value.reduce((s, r) => s + (Number(r.estimated_amount) || 0), 0))
const totalAddAmt = computed(() => addList.value.reduce((s, r) => s + (Number(r.estimated_amount) || 0), 0))
const totalNewBuyAmt = computed(() => newBuyList.value.reduce((s, r) => s + (Number(r.estimated_amount) || 0), 0))

function fmtNum(v: any): string {
  if (v == null || !Number.isFinite(Number(v))) return '0'
  return Math.round(Number(v)).toLocaleString()
}

function fmtDec(v: any, digits = 2): string {
  if (v == null || !Number.isFinite(Number(v))) return '—'
  return Number(v).toFixed(digits)
}

function roeStyle(v: any) {
  if (v == null || !Number.isFinite(Number(v))) return {}
  const n = Number(v)
  if (n >= 12) return { color: '#16a34a', fontWeight: 600 }
  if (n < 8) return { color: '#94a3b8' }
  return {}
}

async function runInspect() {
  const accId = currentAccountId.value
  if (!accId) return
  const reqId = ++inspectReqId
  const reqParams = { ...params }
  const reqParamsKey = serializeInspectParams(reqParams)
  const reqHRev = getAccountRevision(accId)
  const reqSRev = strategyRevision.value
  inspectError.value = ''
  loading.value = true
  try {
    const res = await strategyService.inspectAccount(accId, reqParams)
    if (reqId !== inspectReqId || accId !== currentAccountId.value) return
    inspection.value = res.data
    inspectedAccountId.value = accId
    inspectedParamsKey.value = reqParamsKey
    inspectedHoldingsRev.value = reqHRev
    inspectedStrategyRev.value = reqSRev
    inspectError.value = ''
    lastSyncedAccountId = accId
    lastSyncedHoldingsRev = reqHRev
    lastSyncedStrategyRev = reqSRev
    // Auto-focus the most actionable non-empty tab on load
    if (sellList.value.length > 0) activeTab.value = 'sell'
    else if (addList.value.length > 0) activeTab.value = 'add'
    else if (newBuyList.value.length > 0) activeTab.value = 'new_buy'
    else if (pendingList.value.length > 0) activeTab.value = 'pending'
    else if (overweightList.value.length > 0) activeTab.value = 'overweight'
    else activeTab.value = 'frozen'
  } catch (err: any) {
    if (reqId !== inspectReqId || accId !== currentAccountId.value) return
    const msg = err?.response?.data?.detail || '账户大数巡检失败'
    inspectError.value = msg
    if (
      inspectedAccountId.value !== accId ||
      inspectedParamsKey.value !== reqParamsKey ||
      inspectedHoldingsRev.value !== reqHRev ||
      inspectedStrategyRev.value !== reqSRev
    ) {
      inspection.value = null
      inspectedAccountId.value = ''
      inspectedParamsKey.value = ''
      inspectedHoldingsRev.value = -1
      inspectedStrategyRev.value = -1
    }
    ElMessage.error(msg)
  } finally {
    if (reqId === inspectReqId) loading.value = false
  }
}

const aiContextKey = computed(() => {
  const accId = currentAccountId.value || ''
  return JSON.stringify({
    acc: accId,
    hRev: getAccountRevision(accId),
    sRev: strategyRevision.value,
    maxInd: params.max_industry_pct,
    maxTot: params.max_total_pos_pct,
    roeBuy: params.min_roe_buy,
    roeAdd: params.min_roe_add,
    snapHash: inspection.value?.snapshot_hash || '',
    effParams: inspection.value?.params || null,
    asOf: inspection.value?.overview?.market_pb_date || '',
    pb: inspection.value?.overview?.market_pb ?? null,
    halted: Boolean(inspection.value?.overview?.market_halted),
    assets: inspection.value?.overview?.effective_total_assets ?? inspection.value?.overview?.total_assets ?? null,
    cash: inspection.value?.overview?.cash_balance ?? null,
    reserve: inspection.value?.overview?.reserve_cash ?? null,
    posPct: inspection.value?.overview?.actual_pos_pct ?? null,
    deploy: inspection.value?.overview?.deployable_cash ?? null,
    hCnt: accountHoldings.value.length,
    sell: sellList.value.map((x: any) => [x.ts_code, x.suggested_shares ?? 0]),
    add: addList.value.map((x: any) => [x.ts_code, x.suggested_shares ?? 0]),
    buy: newBuyList.value.map((x: any) => [x.ts_code, x.suggested_shares ?? 0]),
    overweight: overweightList.value.map((x: any) => [x.industry_l1, x.excess_pct ?? 0]),
    frozenCnt: frozenList.value.length,
    pendingCnt: pendingList.value.length,
  })
})

const aiContextStale = computed(
  () => Boolean(aiTask.value.contextKey && aiTask.value.contextKey !== aiContextKey.value),
)

async function runAiDiagnosis(force = false) {
  const accId = currentAccountId.value
  if (!accId) return
  if (aiLoading.value && !force && aiTask.value.contextKey === aiContextKey.value) {
    await aiDiagStore.triggerOrResume('strategy_signals', {
      contextKey: aiContextKey.value,
      accountId: accId,
      contextLabel: aiTask.value.contextLabel,
      force: false,
      runner: async () => aiTask.value.result || {},
    })
    return
  }
  if (!inspectionMatchesCurrent.value || loading.value) {
    ElMessage.warning('请等待当前参数下的巡检结果就绪后再发起 AI 诊断')
    return
  }
  const accName = currentAccount.value?.name || accId || ''
  const snapshotParams = { ...params }
  const snapshotHash = String(inspection.value?.snapshot_hash || '').trim()
  await aiDiagStore.triggerOrResume('strategy_signals', {
    contextKey: aiContextKey.value,
    accountId: accId,
    contextLabel: `${accName} · 上限 ${effectiveMaxIndPct.value}%/${effectiveMaxTotalPct.value}%`,
    force,
    runner: async () => {
      try {
        const res = await strategyService.diagnoseAccountAi(accId, {
          ...snapshotParams,
          ...(snapshotHash ? { expected_snapshot_hash: snapshotHash } : {}),
        })
        return res.data
      } catch (err: any) {
        // 仅当当前展示的仍是发起诊断时的快照，且无更新巡检在途时才清理并刷新
        if (
          err?.response?.status === 409 &&
          accId === currentAccountId.value &&
          !loading.value &&
          (inspection.value?.snapshot_hash || '') === snapshotHash
        ) {
          inspection.value = null
          inspectedAccountId.value = ''
          inspectedParamsKey.value = ''
          inspectedHoldingsRev.value = -1
          inspectedStrategyRev.value = -1
          runInspect()
        }
        throw err
      }
    },
  })
}

function syncIfNeeded(forceHoldings = false) {
  const accId = currentAccountId.value || ''
  if (!accId) return
  const curHRev = getAccountRevision(accId)
  const curSRev = strategyRevision.value
  const scopeOrDataChanged = accId !== lastSyncedAccountId || curHRev !== lastSyncedHoldingsRev || curSRev !== lastSyncedStrategyRev
  const holdingsChanged = forceHoldings || accId !== lastSyncedAccountId || curHRev !== lastSyncedHoldingsRev
  const needsInspect =
    forceHoldings ||
    scopeOrDataChanged ||
    (!loading.value && (!inspection.value || !inspectionMatchesCurrent.value))
  if (scopeOrDataChanged || needsInspect) {
    lastSyncedAccountId = accId
    lastSyncedHoldingsRev = curHRev
    lastSyncedStrategyRev = curSRev
    if (holdingsChanged || accountHoldings.value.length === 0) {
      loadAccountHoldings(holdingsChanged)
    }
    if (needsInspect) {
      runInspect()
    }
  }
}

watch(currentAccountId, () => {
  inspectReqId++
  holdingsReqId++
  inspection.value = null
  inspectedAccountId.value = ''
  inspectedParamsKey.value = ''
  inspectedHoldingsRev.value = -1
  inspectedStrategyRev.value = -1
  inspectError.value = ''
  loading.value = false
  drawerVisible.value = false
  activeStock.value = null
  drawerStockList.value = []
  accountHoldings.value = []
  if (!currentAccountId.value) {
    lastSyncedAccountId = ''
    return
  }
  if (!isRouteActive.value) {
    lastSyncedAccountId = ''
    return
  }
  syncIfNeeded(false)
})

onMounted(() => {
  isRouteActive.value = true
  syncIfNeeded(false)
})

onActivated(() => {
  isRouteActive.value = true
  syncIfNeeded(false)
})

onDeactivated(() => {
  isRouteActive.value = false
})
</script>

<style scoped>
.ss-page {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding-bottom: 24px;
}

.ss-topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
  padding: 10px 14px;
  background: var(--bg-card, #fff);
  border: 1px solid var(--border-color, #e5e7eb);
  border-radius: 12px;
}

.ss-topbar-left,
.ss-topbar-right {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}

.ss-param-group {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}

.ss-param-lbl {
  font-size: 12px;
  color: var(--text-secondary, #64748b);
  white-space: nowrap;
}

.ss-ctx-chip {
  font-size: 12px;
  color: var(--text-secondary, #64748b);
  background: var(--bg-subtle, #f1f5f9);
  padding: 3px 8px;
  border-radius: 6px;
}

.ss-grid-4 {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}

@media (max-width: 1100px) {
  .ss-grid-4 {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 640px) {
  .ss-grid-4 {
    grid-template-columns: 1fr;
  }
}

.dcs-kpi-card {
  background: var(--bg-card, #fff);
  border: 1px solid var(--border-color, #e5e7eb);
  border-radius: 12px;
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.dcs-kpi-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.dcs-kpi-label {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary, #64748b);
}

.dcs-kpi-primary {
  font-size: 22px;
  font-weight: 700;
  line-height: 1.2;
  color: var(--text-primary, #0f172a);
}

.dcs-kpi-primary small {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary, #64748b);
}

.kpi-sep {
  margin: 0 4px;
  color: #cbd5e1;
  font-weight: 400;
}

.dcs-kpi-foot {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary, #64748b);
}

.dcs-pill {
  font-size: 11px;
  padding: 2px 7px;
  border-radius: 999px;
  font-weight: 500;
}
.pill-ok { background: #dcfce7; color: #15803d; }
.pill-sell { background: #fee2e2; color: #b91c1c; }
.pill-buy { background: #dbeafe; color: #1d4ed8; }
.pill-warn { background: #fef3c7; color: #b45309; }

.text-sell { color: #dc2626; }
.text-buy { color: #2563eb; }
.text-warn { color: #d97706; }
.text-muted { color: #94a3b8; }
.mono { font-variant-numeric: tabular-nums; }

.ss-ai-panel {
  background: var(--bg-card, #fff);
  border: 1px solid #bfdbfe;
  border-radius: 12px;
  padding: 14px 16px;
}

.ss-ai-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}

.ss-ai-title {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-weight: 600;
  font-size: 14px;
  color: #1e40af;
}

.ss-engine-tag {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: #eff6ff;
  color: #1d4ed8;
  font-weight: 500;
}

.ss-readonly-tag {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: #f1f5f9;
  color: #475569;
  font-weight: 400;
}

.ss-ai-actions {
  display: flex;
  align-items: center;
  gap: 10px;
}

.ss-ai-loading {
  font-size: 13px;
  color: #64748b;
  padding: 10px 0;
}

.ss-ai-drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  padding-right: 12px;
}

.ss-main-card {
  background: var(--bg-card, #fff);
  border: 1px solid var(--border-color, #e5e7eb);
  border-radius: 12px;
  padding: 14px 16px;
}

.ss-card-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 12px;
}

.ui-seg {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 4px;
  padding: 3px;
  background: var(--bg-subtle, #f1f5f9);
  border-radius: 10px;
}

.ui-seg-item {
  border: none;
  background: transparent;
  padding: 6px 12px;
  border-radius: 8px;
  font-size: 13px;
  font-weight: 500;
  color: var(--text-secondary, #475569);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  transition: all 0.15s ease;
}

.ui-seg-item.is-active {
  background: #fff;
  color: var(--text-primary, #0f172a);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}

.tab-badge {
  font-size: 11px;
  padding: 0 6px;
  border-radius: 999px;
  font-variant-numeric: tabular-nums;
}
.badge-sell { background: #fee2e2; color: #b91c1c; }
.badge-buy { background: #dbeafe; color: #1d4ed8; }
.badge-warn { background: #fef3c7; color: #b45309; }

.stk-cell {
  display: flex;
  flex-direction: column;
  line-height: 1.3;
}
.stk-clickable {
  cursor: pointer;
}
.stk-clickable:hover b {
  color: #2563eb;
  text-decoration: underline;
}
.ind-link {
  cursor: pointer;
  color: #2563eb;
  font-weight: 500;
}
.ind-link:hover {
  text-decoration: underline;
}
.stk-code {
  font-size: 11px;
  color: #94a3b8;
  font-variant-numeric: tabular-nums;
}
.stage-pill {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: #fee2e2;
  color: #b91c1c;
  font-weight: 500;
}
.score-badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  background: #ecfdf5;
  color: #047857;
  font-weight: 600;
  font-size: 12px;
}
.sub-amt {
  font-size: 11px;
  color: #64748b;
}
</style>
