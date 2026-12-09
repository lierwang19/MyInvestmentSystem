<template>
  <div class="bt-page">
    <!-- ── 顶栏：全市场 PIT 数据范围 + 对比开关 + 新建回测 ── -->
    <div class="bt-topbar">
      <div class="bt-topbar-left">
        <span class="bt-range-pill" v-if="dataRange">
          <span class="bt-dot" :class="dataRange.pit_available ? 'dot-pit' : 'dot-legacy'" />
          <template v-if="dataRange.pit_available">
            全市场 PIT 底座：{{ dataRange.pit_start }} ~ {{ dataRange.pit_end }}（{{ dataRange.pit_stock_count.toLocaleString() }} 只）
          </template>
          <template v-else-if="dataRange.legacy_available">
            旧估值底座：{{ dataRange.legacy_start }} ~ {{ dataRange.legacy_end }}（{{ dataRange.legacy_stock_count }} 只）
          </template>
          <template v-else>未检测到历史估值数据</template>
        </span>
      </div>
      <div class="bt-topbar-right">
        <el-button
          size="small"
          :type="compareMode ? 'warning' : 'default'"
          plain
          :disabled="completedBacktests.length < 2"
          @click="toggleCompareMode"
        >
          {{ compareMode ? `退出对比 (${compareIds.length})` : '多回测对比' }}
        </el-button>
        <el-button type="primary" size="small" @click="openRunDialog()">
          <el-icon><VideoPlay /></el-icon> 新建回测
        </el-button>
      </div>
    </div>

    <!-- ── 正在运行的异步回测进度条 ── -->
    <div v-if="activeRunningTask" class="bt-running-bar">
      <div class="bt-run-info">
        <span class="bt-run-title">正在运行：{{ activeRunningTask.name }}</span>
        <span class="bt-run-msg">{{ activeRunningTask.progress_msg || '初始化中...' }}</span>
      </div>
      <el-progress :percentage="activeRunningTask.progress || 5" style="flex: 1; max-width: 340px" />
      <el-button size="small" type="danger" plain @click="cancelRunningTask(activeRunningTask.id)">取消</el-button>
    </div>

    <!-- ── 主左右双栏 ── -->
    <div class="bt-layout">
      <!-- 左侧历史列表 -->
      <aside class="bt-history">
        <div class="bt-panel-head">
          <span class="bt-panel-title">历史回测 ({{ backtests.length }})</span>
        </div>
        <div v-if="loadingList" style="padding: 14px"><el-skeleton :rows="4" animated /></div>
        <div v-else-if="backtests.length === 0" style="padding: 16px">
          <EmptyState
            title="暂无回测"
            desc="新建一次全市场无未来函数历史验证"
            action-label="新建回测"
            @action="openRunDialog()"
          />
        </div>
        <div
          v-for="bt in backtests"
          :key="bt.id"
          class="bt-hist-item"
          :class="{ active: !compareMode && selectedId === bt.id, compared: compareMode && compareIds.includes(bt.id) }"
          @click="handleHistoryClick(bt)"
        >
          <div class="bt-hist-head">
            <el-checkbox
              v-if="compareMode"
              :model-value="compareIds.includes(bt.id)"
              :disabled="bt.status !== 'completed'"
              @click.stop
              @change="toggleCompareId(bt.id)"
            />
            <span class="bt-hist-name" :title="bt.name">{{ bt.name }}</span>
            <div class="bt-hist-ops" @click.stop>
              <button type="button" class="icon-btn" title="复用参数重跑" @click="rerunFromRecord(bt)">↻</button>
              <button type="button" class="icon-btn danger" title="删除回测" @click="confirmDelete(bt)">×</button>
            </div>
          </div>
          <div class="bt-hist-dates mono">{{ bt.start_date }} ~ {{ bt.end_date }}</div>
          <div class="bt-hist-metrics" v-if="bt.status === 'completed' && bt.result">
            <span class="mono ret-val" :class="returnClass(bt.result.return_pct)">
              {{ bt.result.return_pct >= 0 ? '+' : '' }}{{ bt.result.return_pct }}%
            </span>
            <span class="mono dd-val">DD {{ bt.result.max_drawdown_pct }}%</span>
            <span class="mode-tag" v-if="bt.result.data_mode_used === 'pit_full'">PIT</span>
          </div>
          <div class="bt-hist-status" v-else>
            <el-tag :type="statusType(bt.status)" size="small">{{ statusLabel(bt.status) }}</el-tag>
            <span v-if="bt.status === 'running'" class="mono muted">{{ bt.progress || 0 }}%</span>
          </div>
        </div>
      </aside>

      <!-- 右侧工作区 -->
      <main class="bt-detail">
        <!-- ── 多回测叠加对比视图 ── -->
        <template v-if="compareMode">
          <div v-if="compareIds.length < 2" class="bt-empty-box">
            <EmptyState title="请勾选 2~4 条已完成的回测" desc="在左侧列表勾选需要对比的回测记录，将自动叠加净值曲线与核心指标" />
          </div>
          <template v-else>
            <div class="bt-card">
              <div class="bt-panel-head">
                <span class="bt-panel-title">多回测净值叠加对比（基准 100）</span>
              </div>
              <div ref="compareChartRef" class="bt-chart-main" />
            </div>

            <div class="bt-card">
              <div class="bt-panel-head"><span class="bt-panel-title">核心绩效横向对比</span></div>
              <el-table :data="comparedRecords" size="small" style="width: 100%">
                <el-table-column prop="name" label="回测名称" min-width="160" />
                <el-table-column label="区间" width="165">
                  <template #default="{ row }"><span class="mono muted">{{ row.start_date }} ~ {{ row.end_date }}</span></template>
                </el-table-column>
                <el-table-column label="总收益" width="90" align="right">
                  <template #default="{ row }">
                    <span class="mono" :class="returnClass(row.result?.return_pct ?? 0)">
                      {{ fmtSignedPct(row.result?.return_pct) }}
                    </span>
                  </template>
                </el-table-column>
                <el-table-column label="年化 CAGR" width="95" align="right">
                  <template #default="{ row }"><span class="mono">{{ fmtSignedPct(row.result?.cagr_pct) }}</span></template>
                </el-table-column>
                <el-table-column label="超额 Alpha" width="95" align="right">
                  <template #default="{ row }"><span class="mono">{{ fmtSignedPct(row.result?.alpha_pct) }}</span></template>
                </el-table-column>
                <el-table-column label="最大回撤" width="88" align="right">
                  <template #default="{ row }"><span class="mono text-warn">{{ row.result?.max_drawdown_pct ?? '—' }}%</span></template>
                </el-table-column>
                <el-table-column label="夏普" width="70" align="right">
                  <template #default="{ row }"><span class="mono">{{ row.result?.sharpe_ratio ?? '—' }}</span></template>
                </el-table-column>
                <el-table-column label="平均仓位" width="82" align="right">
                  <template #default="{ row }"><span class="mono">{{ row.result?.avg_position_pct != null ? `${row.result.avg_position_pct}%` : '—' }}</span></template>
                </el-table-column>
                <el-table-column label="胜率" width="76" align="right">
                  <template #default="{ row }"><span class="mono">{{ row.result?.win_rate_pct != null ? `${row.result.win_rate_pct}%` : '—' }}</span></template>
                </el-table-column>
              </el-table>
            </div>
          </template>
        </template>

        <!-- ── 单回测详情视图 ── -->
        <template v-else>
          <div v-if="!selectedRecord" class="bt-empty-box">
            <EmptyState title="选择回测查看详情" desc="从左侧列表选择一条回测记录，或点击右上角新建回测" />
          </div>
          <div v-else-if="loadingDetail" class="bt-card" style="padding: 20px">
            <el-skeleton :rows="8" animated />
          </div>
          <template v-else>
            <!-- 6 列专业 KPI 卡 -->
            <div class="bt-kpi-6">
              <article class="dcs-kpi-card">
                <div class="dcs-kpi-head">
                  <span class="dcs-kpi-label">总收益率</span>
                  <span class="dcs-pill pill-info" v-if="detailResult.benchmark_name">{{ detailResult.benchmark_name }}</span>
                </div>
                <div class="dcs-kpi-primary mono" :class="returnClass(detailResult.return_pct)">
                  {{ fmtSignedPct(detailResult.return_pct) }}
                </div>
                <p class="dcs-kpi-foot mono">
                  基准 {{ fmtSignedPct(detailResult.benchmark_return_pct) }} · Alpha {{ fmtSignedPct(detailResult.alpha_pct) }}
                </p>
              </article>

              <article class="dcs-kpi-card">
                <div class="dcs-kpi-head"><span class="dcs-kpi-label">年化 CAGR</span></div>
                <div class="dcs-kpi-primary mono" :class="returnClass(detailResult.cagr_pct ?? 0)">
                  {{ fmtSignedPct(detailResult.cagr_pct) }}
                </div>
                <p class="dcs-kpi-foot mono">期末 ¥{{ formatNav(detailResult.final_nav) }}</p>
              </article>

              <article class="dcs-kpi-card kpi-warn">
                <div class="dcs-kpi-head"><span class="dcs-kpi-label">最大回撤</span></div>
                <div class="dcs-kpi-primary mono text-warn">{{ detailResult.max_drawdown_pct }}%</div>
                <p class="dcs-kpi-foot mono">卡玛 {{ detailResult.calmar_ratio ?? '—' }}</p>
              </article>

              <article class="dcs-kpi-card">
                <div class="dcs-kpi-head"><span class="dcs-kpi-label">夏普比率</span></div>
                <div class="dcs-kpi-primary mono">{{ detailResult.sharpe_ratio ?? '—' }}</div>
                <p class="dcs-kpi-foot mono">调仓 {{ detailResult.nav_count }} 期 ({{ detailResult.rebalance_freq === 'quarterly' ? '季' : '月' }})</p>
              </article>

              <article class="dcs-kpi-card">
                <div class="dcs-kpi-head"><span class="dcs-kpi-label">仓位与持股</span></div>
                <div class="dcs-kpi-primary mono">
                  {{ detailResult.avg_position_pct != null ? `${detailResult.avg_position_pct}%` : '—' }}
                </div>
                <p class="dcs-kpi-foot mono">均持 {{ detailResult.avg_holdings ?? '—' }} 只 · 峰值 {{ detailResult.max_holdings ?? '—' }} 只</p>
              </article>

              <article class="dcs-kpi-card">
                <div class="dcs-kpi-head"><span class="dcs-kpi-label">胜率 &amp; 税费</span></div>
                <div class="dcs-kpi-primary mono">
                  {{ detailResult.win_rate_pct != null ? `${detailResult.win_rate_pct}%` : '—' }}
                </div>
                <p class="dcs-kpi-foot mono">
                  {{ detailResult.trade_count }} 笔 · 税费 ¥{{ Math.round(detailResult.total_fees || 0).toLocaleString() }}
                </p>
              </article>
            </div>

            <!-- 净值 vs 基准 + 仓位 & 水下回撤 双图 -->
            <div class="bt-card">
              <div class="bt-panel-head">
                <span class="bt-panel-title">净值对比、仓位分布与动态水下回撤</span>
                <span class="bt-meta-tags">
                  <el-tag size="small" effect="plain">{{ detailResult.data_mode_used === 'pit_full' ? '全市场 PIT' : '旧估值表' }}</el-tag>
                  <el-tag v-if="detailResult.universe_stock_count" size="small" effect="plain" type="info">
                    覆盖 {{ detailResult.universe_stock_count.toLocaleString() }} 股
                  </el-tag>
                </span>
              </div>
              <div ref="navChartRef" class="bt-chart-main" />
              <div ref="ddChartRef" class="bt-chart-sub" />
            </div>

            <!-- 底部胶囊 Tab：交易明细 / 持仓快照 / 盈亏归因 / 参数快照 -->
            <div class="bt-card">
              <div class="bt-tab-bar">
                <div class="ui-seg" role="tablist">
                  <button type="button" class="ui-seg-btn" :class="{ 'is-active': detailTab === 'trades' }" @click="detailTab = 'trades'">
                    交易明细 ({{ trades.length }})
                  </button>
                  <button type="button" class="ui-seg-btn" :class="{ 'is-active': detailTab === 'positions' }" @click="detailTab = 'positions'">
                    持仓快照 ({{ positionsData.positions.length }})
                  </button>
                  <button type="button" class="ui-seg-btn" :class="{ 'is-active': detailTab === 'attribution' }" @click="detailTab = 'attribution'">
                    盈亏归因 ({{ attributionData.by_stock.length }})
                  </button>
                  <button type="button" class="ui-seg-btn" :class="{ 'is-active': detailTab === 'params' }" @click="detailTab = 'params'">
                    参数快照
                  </button>
                </div>

                <!-- Tab 专属筛选器 -->
                <div class="bt-tab-tools">
                  <template v-if="detailTab === 'trades'">
                    <el-input v-model="tradeKeyword" size="small" placeholder="搜索代码/名称…" clearable style="width: 150px" />
                    <div class="ui-seg ui-seg--sm">
                      <button type="button" class="ui-seg-btn" :class="{ 'is-active': tradeFilter === '' }" @click="tradeFilter = ''">全部</button>
                      <button type="button" class="ui-seg-btn" :class="{ 'is-active': tradeFilter === 'BUY' }" @click="tradeFilter = 'BUY'">买入</button>
                      <button type="button" class="ui-seg-btn" :class="{ 'is-active': tradeFilter === 'SELL' }" @click="tradeFilter = 'SELL'">卖出</button>
                    </div>
                  </template>
                  <template v-else-if="detailTab === 'positions' && positionsData.dates.length">
                    <el-select v-model="activePosDate" size="small" style="width: 140px" @change="fetchPositionsForDate">
                      <el-option v-for="d in positionsData.dates" :key="d" :label="d" :value="d" />
                    </el-select>
                  </template>
                  <template v-else-if="detailTab === 'attribution'">
                    <div class="ui-seg ui-seg--sm">
                      <button type="button" class="ui-seg-btn" :class="{ 'is-active': attrDim === 'stock' }" @click="attrDim = 'stock'">按个股</button>
                      <button type="button" class="ui-seg-btn" :class="{ 'is-active': attrDim === 'industry' }" @click="attrDim = 'industry'">按行业</button>
                    </div>
                  </template>
                  <template v-else-if="detailTab === 'params' && selectedRecord?.params?.config">
                    <el-button size="small" type="primary" plain @click="applyParamsToStrategy">
                      应用此参数到策略配置
                    </el-button>
                  </template>
                </div>
              </div>

              <!-- Tab 1: 交易明细 -->
              <el-table v-if="detailTab === 'trades'" :data="filteredTrades" max-height="360" size="small" style="width: 100%">
                <el-table-column prop="date" label="日期" width="96" sortable />
                <el-table-column label="标的" min-width="145">
                  <template #default="{ row }">
                    <button type="button" class="stock-link-btn" @click="openDrawer(row)">
                      <span class="stock-name">{{ row.name || row.ts_code }}</span>
                      <span class="stock-code mono">{{ row.ts_code }}</span>
                    </button>
                  </template>
                </el-table-column>
                <el-table-column prop="industry" label="行业" width="100" />
                <el-table-column label="方向" width="66" align="center">
                  <template #default="{ row }">
                    <el-tag :type="row.action === 'BUY' ? 'danger' : 'success'" effect="dark" size="small">
                      {{ row.action === 'BUY' ? '买' : '卖' }}
                    </el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="数量" width="80" align="right">
                  <template #default="{ row }"><span class="mono">{{ row.quantity.toLocaleString() }}</span></template>
                </el-table-column>
                <el-table-column label="价格" width="76" align="right">
                  <template #default="{ row }"><span class="mono">{{ row.price?.toFixed(2) }}</span></template>
                </el-table-column>
                <el-table-column label="金额" width="100" align="right">
                  <template #default="{ row }"><span class="mono">¥{{ Math.round(row.amount || 0).toLocaleString() }}</span></template>
                </el-table-column>
                <el-table-column label="税费" width="76" align="right">
                  <template #default="{ row }">
                    <span class="mono muted">¥{{ ((row.commission || 0) + (row.stamp_tax || 0)).toFixed(1) }}</span>
                  </template>
                </el-table-column>
                <el-table-column prop="reason_text" label="依据" min-width="180">
                  <template #default="{ row }"><span class="muted">{{ row.reason_text }}</span></template>
                </el-table-column>
              </el-table>

              <!-- Tab 2: 持仓快照 -->
              <div v-else-if="detailTab === 'positions'" class="bt-pos-wrap">
                <div v-if="positionsData.industries.length" class="bt-ind-chips">
                  <span v-for="ind in positionsData.industries.slice(0, 10)" :key="ind.industry" class="bt-ind-chip">
                    {{ ind.industry }} <strong class="mono">{{ ind.weight_pct }}%</strong> ({{ ind.count }})
                  </span>
                </div>
                <el-table :data="positionsData.positions" max-height="340" size="small" style="width: 100%">
                  <el-table-column label="标的" min-width="150">
                    <template #default="{ row }">
                      <button type="button" class="stock-link-btn" @click="openDrawer(row)">
                        <span class="stock-name">{{ row.name || row.ts_code }}</span>
                        <span class="stock-code mono">{{ row.ts_code }}</span>
                      </button>
                    </template>
                  </el-table-column>
                  <el-table-column prop="industry" label="行业" width="110" />
                  <el-table-column label="持股" width="85" align="right">
                    <template #default="{ row }"><span class="mono">{{ row.quantity.toLocaleString() }}</span></template>
                  </el-table-column>
                  <el-table-column label="均价" width="80" align="right">
                    <template #default="{ row }"><span class="mono">{{ Number(row.avg_cost).toFixed(2) }}</span></template>
                  </el-table-column>
                  <el-table-column label="市值" width="106" align="right">
                    <template #default="{ row }"><span class="mono">¥{{ Math.round(row.market_value).toLocaleString() }}</span></template>
                  </el-table-column>
                  <el-table-column label="权重" width="76" align="right">
                    <template #default="{ row }"><span class="mono">{{ row.weight_pct }}%</span></template>
                  </el-table-column>
                  <el-table-column label="浮动盈亏" width="140" align="right">
                    <template #default="{ row }">
                      <span class="mono" :class="returnClass(row.unrealized_pnl)">
                        {{ row.unrealized_pnl >= 0 ? '+' : '' }}¥{{ Math.round(row.unrealized_pnl).toLocaleString() }}
                        ({{ fmtSignedPct(row.unrealized_pnl_pct) }})
                      </span>
                    </template>
                  </el-table-column>
                </el-table>
              </div>

              <!-- Tab 3: 盈亏归因 -->
              <template v-else-if="detailTab === 'attribution'">
                <el-table v-if="attrDim === 'stock'" :data="attributionData.by_stock" max-height="360" size="small" style="width: 100%">
                  <el-table-column label="标的" min-width="150">
                    <template #default="{ row }">
                      <button type="button" class="stock-link-btn" @click="openDrawer(row)">
                        <span class="stock-name">{{ row.name || row.ts_code }}</span>
                        <span class="stock-code mono">{{ row.ts_code }}</span>
                      </button>
                    </template>
                  </el-table-column>
                  <el-table-column prop="industry" label="行业" width="105" />
                  <el-table-column label="累计买入" width="105" align="right">
                    <template #default="{ row }"><span class="mono">¥{{ Math.round(row.buy_amount).toLocaleString() }}</span></template>
                  </el-table-column>
                  <el-table-column label="累计卖出" width="105" align="right">
                    <template #default="{ row }"><span class="mono">¥{{ Math.round(row.sell_amount).toLocaleString() }}</span></template>
                  </el-table-column>
                  <el-table-column label="期末市值" width="105" align="right">
                    <template #default="{ row }"><span class="mono">¥{{ Math.round(row.ending_mv).toLocaleString() }}</span></template>
                  </el-table-column>
                  <el-table-column label="净盈亏" width="115" align="right" sortable prop="net_pnl">
                    <template #default="{ row }">
                      <span class="mono" :class="returnClass(row.net_pnl)">
                        {{ row.net_pnl >= 0 ? '+' : '' }}¥{{ Math.round(row.net_pnl).toLocaleString() }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="收益率" width="90" align="right" sortable prop="roi_pct">
                    <template #default="{ row }">
                      <span class="mono" :class="returnClass(row.roi_pct)">{{ fmtSignedPct(row.roi_pct) }}</span>
                    </template>
                  </el-table-column>
                </el-table>

                <el-table v-else :data="attributionData.by_industry" max-height="360" size="small" style="width: 100%">
                  <el-table-column prop="industry" label="行业" min-width="130" />
                  <el-table-column prop="stock_count" label="标的数" width="76" align="right" />
                  <el-table-column label="累计买入" width="115" align="right">
                    <template #default="{ row }"><span class="mono">¥{{ Math.round(row.buy_amount).toLocaleString() }}</span></template>
                  </el-table-column>
                  <el-table-column label="累计卖出" width="115" align="right">
                    <template #default="{ row }"><span class="mono">¥{{ Math.round(row.sell_amount).toLocaleString() }}</span></template>
                  </el-table-column>
                  <el-table-column label="期末市值" width="115" align="right">
                    <template #default="{ row }"><span class="mono">¥{{ Math.round(row.ending_mv).toLocaleString() }}</span></template>
                  </el-table-column>
                  <el-table-column label="净盈亏" width="120" align="right" sortable prop="net_pnl">
                    <template #default="{ row }">
                      <span class="mono" :class="returnClass(row.net_pnl)">
                        {{ row.net_pnl >= 0 ? '+' : '' }}¥{{ Math.round(row.net_pnl).toLocaleString() }}
                      </span>
                    </template>
                  </el-table-column>
                  <el-table-column label="行业 ROI" width="90" align="right" sortable prop="roi_pct">
                    <template #default="{ row }">
                      <span class="mono" :class="returnClass(row.roi_pct)">{{ fmtSignedPct(row.roi_pct) }}</span>
                    </template>
                  </el-table-column>
                </el-table>
              </template>

              <!-- Tab 4: 参数快照 -->
              <div v-else class="bt-params-box">
                <pre v-if="selectedRecord?.params && Object.keys(selectedRecord.params).length" class="bt-json-pre">{{ JSON.stringify(selectedRecord.params, null, 2) }}</pre>
                <el-empty v-else description="该历史记录为旧版回测，未保存参数快照" />
              </div>
            </div>
          </template>
        </template>
      </main>
    </div>

    <!-- ── 新建回测弹窗（含临时参数微调） ── -->
    <el-dialog v-model="showRunDialog" title="新建历史回测" width="560px" :close-on-click-modal="false">
      <el-form label-width="102px" size="small" @submit.prevent>
        <el-form-item label="策略">
          <el-select v-model="form.strategy_id" style="width: 100%">
            <el-option v-for="s in strategies" :key="s.id" :label="`${s.name} (${s.id})`" :value="s.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="回测名称">
          <el-input v-model="form.name" placeholder="留空自动生成" clearable />
        </el-form-item>
        <el-form-item label="快捷区间">
          <div class="bt-quick-dates">
            <el-button size="small" plain @click="applyDatePreset(1)">近 1 年</el-button>
            <el-button size="small" plain @click="applyDatePreset(3)">近 3 年</el-button>
            <el-button size="small" plain @click="applyDatePreset(5)">近 5 年</el-button>
            <el-button size="small" plain @click="applyDatePreset(0)">全部可用</el-button>
          </div>
        </el-form-item>
        <el-form-item label="起止日期">
          <div style="display: flex; gap: 8px; width: 100%">
            <el-date-picker v-model="form.start_date" type="date" value-format="YYYY-MM-DD" style="flex: 1" />
            <el-date-picker v-model="form.end_date" type="date" value-format="YYYY-MM-DD" style="flex: 1" />
          </div>
        </el-form-item>
        <el-form-item label="初始资金 (¥)">
          <el-input-number v-model="form.init_cash" :min="10000" :step="100000" style="width: 100%" :controls="false" />
        </el-form-item>
        <el-form-item label="调仓频率 / 模式">
          <div style="display: flex; gap: 8px; width: 100%">
            <el-select v-model="form.rebalance_freq" style="flex: 1">
              <el-option label="月度调仓（月末）" value="monthly" />
              <el-option label="季度调仓（季末）" value="quarterly" />
            </el-select>
            <el-select v-model="form.data_mode" style="flex: 1">
              <el-option label="自动优先全市场 PIT" value="auto" />
              <el-option label="强制全市场 PIT" value="pit_full" :disabled="!dataRange?.pit_available" />
              <el-option label="兼容旧估值表" value="legacy_daily_valuation" :disabled="!dataRange?.legacy_available" />
            </el-select>
          </div>
        </el-form-item>

        <!-- 可折叠临时参数微调 -->
        <div class="bt-override-box">
          <el-checkbox v-model="enableOverride">本次实验临时微调参数（不修改线上策略文件）</el-checkbox>
          <div v-if="enableOverride" class="bt-override-grid">
            <div class="bt-ov-field">
              <label>PB 上限</label>
              <el-input-number v-model="overrideForm.max_pb" :min="0.2" :max="10" :step="0.1" :precision="2" size="small" />
            </div>
            <div class="bt-ov-field">
              <label>PE 上限</label>
              <el-input-number v-model="overrideForm.max_pe" :min="2" :max="100" :step="1" :precision="1" size="small" />
            </div>
            <div class="bt-ov-field">
              <label>市场暂停 PB</label>
              <el-input-number v-model="overrideForm.market_pb_halt" :min="0.8" :max="8" :step="0.1" :precision="2" size="small" />
            </div>
            <div class="bt-ov-field">
              <label>单行业上限 %</label>
              <el-input-number v-model="overrideForm.max_industry_pct" :min="1" :max="30" :step="0.5" :precision="1" size="small" />
            </div>
            <div class="bt-ov-field">
              <label>总仓位上限 %</label>
              <el-input-number v-model="overrideForm.max_total_position_pct" :min="20" :max="100" :step="5" :precision="1" size="small" />
            </div>
            <div class="bt-ov-field">
              <label>止盈模式</label>
              <el-select v-model="overrideForm.sell_method" size="small">
                <el-option label="一年低点涨幅" value="from_1y_low" />
                <el-option label="买入 PB 分桶" value="from_buy_pb" />
              </el-select>
            </div>
          </div>
        </div>
      </el-form>
      <template #footer>
        <el-button @click="showRunDialog = false">取消</el-button>
        <el-button type="primary" :loading="submitting" @click="submitBacktest">后台运行回测</el-button>
      </template>
    </el-dialog>

    <StockWorkspaceDrawer
      v-model:visible="drawerVisible"
      context="stock_pool"
      :stock="drawerStock"
      :stock-list="[]"
      @select-stock="(s: any) => { drawerStock = s }"
    />
  </div>
</template>

<script setup lang="ts">
import { ref, computed, nextTick, watch, onMounted, onUnmounted, onActivated } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { VideoPlay } from '@element-plus/icons-vue'
import echarts, { type ECharts } from '../utils/echarts'
import { getChartColors, buildAxisCommon, buildTooltipTheme, buildLegendTheme } from '../utils/chartTheme'
import {
  backtestService,
  type BacktestDataRange,
  type BacktestRecord,
  type BacktestSummaryMetrics,
  type NavRecord,
  type TradeRecord,
  type PositionSnapshotRecord,
  type AttributionStockItem,
  type AttributionIndustryItem,
} from '../services/backtest'
import { strategyService, type Strategy } from '../services/strategy'
import { userMessage } from '../api'
import EmptyState from '../components/EmptyState.vue'
import StockWorkspaceDrawer from '../components/StockWorkspaceDrawer.vue'

defineOptions({ name: 'BacktestCenter' })

const route = useRoute()

const dataRange = ref<BacktestDataRange | null>(null)
const strategies = ref<Strategy[]>([])
const backtests = ref<BacktestRecord[]>([])
const selectedId = ref<number | null>(null)
const loadingList = ref(false)
const loadingDetail = ref(false)
const submitting = ref(false)
const showRunDialog = ref(false)

// Compare mode
const compareMode = ref(false)
const compareIds = ref<number[]>([])
const compareNavMap = ref<Record<number, NavRecord[]>>({})

// Detail data
const navData = ref<NavRecord[]>([])
const trades = ref<TradeRecord[]>([])
const positionsData = ref<{
  dates: string[]
  active_date: string | null
  positions: PositionSnapshotRecord[]
  industries: Array<{ industry: string; market_value: number; weight_pct: number; count: number }>
}>({ dates: [], active_date: null, positions: [], industries: [] })
const activePosDate = ref('')
const attributionData = ref<{ by_stock: AttributionStockItem[]; by_industry: AttributionIndustryItem[] }>({
  by_stock: [],
  by_industry: [],
})

const detailTab = ref<'trades' | 'positions' | 'attribution' | 'params'>('trades')
const tradeFilter = ref('')
const tradeKeyword = ref('')
const attrDim = ref<'stock' | 'industry'>('stock')

// Drawer
const drawerVisible = ref(false)
const drawerStock = ref<any>(null)

// Charts
const navChartRef = ref<HTMLDivElement | null>(null)
const ddChartRef = ref<HTMLDivElement | null>(null)
const compareChartRef = ref<HTMLDivElement | null>(null)
let navChart: ECharts | null = null
let ddChart: ECharts | null = null
let compareChart: ECharts | null = null
let themeObserver: MutationObserver | null = null
let pollTimer: number | null = null

// Run form
const form = ref({
  strategy_id: 'dashu_v1',
  name: '',
  start_date: '2024-03-01',
  end_date: '2024-12-31',
  init_cash: 1_000_000,
  rebalance_freq: 'monthly' as 'monthly' | 'quarterly',
  data_mode: 'auto' as 'auto' | 'pit_full' | 'legacy_daily_valuation',
})

const enableOverride = ref(false)
const overrideForm = ref({
  max_pb: 2.0,
  max_pe: 20.0,
  market_pb_halt: 2.5,
  max_industry_pct: 3.0,
  max_total_position_pct: 66.7,
  sell_method: 'from_1y_low' as 'from_1y_low' | 'from_buy_pb',
})

// Computed
const selectedRecord = computed(() => backtests.value.find(b => b.id === selectedId.value) || null)
const detailResult = computed<BacktestSummaryMetrics>(() => selectedRecord.value?.result || {
  final_nav: 0, return_pct: 0, max_drawdown_pct: 0, nav_count: 0, trade_count: 0,
})
const completedBacktests = computed(() => backtests.value.filter(b => b.status === 'completed'))
const comparedRecords = computed(() => backtests.value.filter(b => compareIds.value.includes(b.id)))
const activeRunningTask = computed(() => backtests.value.find(b => b.status === 'running') || null)

const filteredTrades = computed(() => {
  const kw = tradeKeyword.value.trim().toLowerCase()
  return trades.value.filter((t) => {
    if (tradeFilter.value && t.action !== tradeFilter.value) return false
    if (!kw) return true
    return (t.ts_code || '').toLowerCase().includes(kw) || (t.name || '').toLowerCase().includes(kw)
  })
})

// Helpers
const returnClass = (v: number) => (v > 0 ? 'positive' : v < 0 ? 'negative' : '')
const fmtSignedPct = (v?: number | null) => {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return '—'
  const n = Number(v)
  return `${n >= 0 ? '+' : ''}${n.toFixed(2)}%`
}
const formatNav = (v: number) => {
  if (!v) return '0'
  return v >= 10000 ? `${(v / 10000).toFixed(2)}万` : v.toFixed(0)
}
const statusType = (s: string) => (s === 'completed' ? 'success' : s === 'failed' ? 'danger' : s === 'cancelled' ? 'info' : 'warning')
const statusLabel = (s: string) => (s === 'completed' ? '完成' : s === 'failed' ? '失败' : s === 'cancelled' ? '已取消' : '运行中')

// Fetching
const fetchDataRange = async () => {
  try {
    const res = await backtestService.getDataRange()
    if (res.data.status === 'success') {
      dataRange.value = res.data.data
      if (dataRange.value?.recommended_start && dataRange.value?.recommended_end) {
        form.value.start_date = dataRange.value.recommended_start
        form.value.end_date = dataRange.value.recommended_end
      }
    }
  } catch { /* silent */ }
}

const fetchStrategies = async () => {
  try {
    const res = await strategyService.listStrategies()
    if (res.data.status === 'success') {
      strategies.value = res.data.data || []
    }
  } catch { /* silent */ }
}

const fetchList = async () => {
  loadingList.value = true
  try {
    const res = await backtestService.listBacktests()
    if (res.data.status === 'success') {
      backtests.value = res.data.data || []
      ensurePolling()
    }
  } finally {
    loadingList.value = false
  }
}

const selectBacktest = async (id: number) => {
  selectedId.value = id
  loadingDetail.value = true
  navData.value = []
  trades.value = []
  positionsData.value = { dates: [], active_date: null, positions: [], industries: [] }
  attributionData.value = { by_stock: [], by_industry: [] }
  try {
    const [navRes, tradeRes, posRes, attrRes] = await Promise.all([
      backtestService.getNav(id),
      backtestService.getTrades(id),
      backtestService.getPositions(id),
      backtestService.getAttribution(id),
    ])
    if (navRes.data.status === 'success') navData.value = navRes.data.data || []
    if (tradeRes.data.status === 'success') trades.value = tradeRes.data.data || []
    if (posRes.data.status === 'success') {
      positionsData.value = posRes.data.data
      activePosDate.value = posRes.data.data.active_date || ''
    }
    if (attrRes.data.status === 'success') attributionData.value = attrRes.data.data
  } finally {
    loadingDetail.value = false
    await nextTick()
    renderDetailCharts()
  }
}

const fetchPositionsForDate = async (d: string) => {
  if (!selectedId.value) return
  const res = await backtestService.getPositions(selectedId.value, d)
  if (res.data.status === 'success') {
    positionsData.value = res.data.data
  }
}

const handleHistoryClick = (bt: BacktestRecord) => {
  if (compareMode.value) {
    if (bt.status === 'completed') toggleCompareId(bt.id)
    return
  }
  if (selectedId.value !== bt.id) selectBacktest(bt.id)
}

// Compare mode
const toggleCompareMode = async () => {
  compareMode.value = !compareMode.value
  if (compareMode.value) {
    compareIds.value = completedBacktests.value.slice(0, 2).map(b => b.id)
    await loadCompareNavs()
  } else {
    compareChart?.dispose()
    compareChart = null
    if (selectedId.value) {
      await nextTick()
      renderDetailCharts()
    }
  }
}

const toggleCompareId = async (id: number) => {
  const idx = compareIds.value.indexOf(id)
  if (idx >= 0) {
    compareIds.value.splice(idx, 1)
  } else {
    if (compareIds.value.length >= 4) {
      ElMessage.warning('最多同时对比 4 条回测')
      return
    }
    compareIds.value.push(id)
  }
  await loadCompareNavs()
}

const loadCompareNavs = async () => {
  const missing = compareIds.value.filter(id => !compareNavMap.value[id])
  if (missing.length) {
    const results = await Promise.all(missing.map(id => backtestService.getNav(id)))
    missing.forEach((id, i) => {
      const r = results[i]
      if (r?.data?.status === 'success') {
        compareNavMap.value[id] = r.data.data || []
      }
    })
  }
  await nextTick()
  renderCompareChart()
}

// Polling for async backtest
const stopPolling = () => {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
}

const ensurePolling = () => {
  const runningItem = backtests.value.find(b => b.status === 'running')
  if (!runningItem) {
    stopPolling()
    return
  }
  if (pollTimer !== null) return
  pollTimer = window.setInterval(async () => {
    const target = backtests.value.find(b => b.status === 'running')
    if (!target) {
      stopPolling()
      return
    }
    try {
      const res = await backtestService.getStatus(target.id)
      if (res.data.status === 'success') {
        const d = res.data.data
        target.status = d.status
        target.progress = d.progress
        target.progress_msg = d.progress_msg
        if (d.status !== 'running') {
          stopPolling()
          await fetchList()
          if (d.status === 'completed') {
            ElMessage.success(`回测「${target.name}」完成，收益率 ${d.result?.return_pct ?? 0}%`)
            selectBacktest(target.id)
          } else if (d.status === 'failed') {
            ElMessage.error(`回测失败: ${d.result?.error || '未知错误'}`)
          }
        }
      }
    } catch { /* retry next tick */ }
  }, 1500)
}

const cancelRunningTask = async (id: number) => {
  try {
    await backtestService.cancelBacktest(id)
    ElMessage.info('已请求取消回测')
  } catch { /* silent */ }
}

// Dialog actions
const openRunDialog = (presetStrategy?: string) => {
  if (presetStrategy) form.value.strategy_id = presetStrategy
  showRunDialog.value = true
}

const applyDatePreset = (years: number) => {
  const dr = dataRange.value
  const end = dr?.pit_end || dr?.legacy_end || form.value.end_date
  const minStart = dr?.pit_start || dr?.legacy_start || '2024-03-01'
  form.value.end_date = end
  if (years <= 0) {
    form.value.start_date = minStart
    return
  }
  const dt = new Date(end)
  dt.setFullYear(dt.getFullYear() - years)
  const cand = dt.toISOString().slice(0, 10)
  form.value.start_date = cand < minStart ? minStart : cand
}

const rerunFromRecord = (bt: BacktestRecord) => {
  form.value.strategy_id = bt.strategy_id
  form.value.name = `${bt.name} (重跑)`
  form.value.start_date = bt.start_date
  form.value.end_date = bt.end_date
  form.value.init_cash = bt.init_cash
  form.value.rebalance_freq = (bt.params?.rebalance_freq as 'monthly' | 'quarterly') || 'monthly'
  const cfg = bt.params?.config
  if (cfg) {
    enableOverride.value = true
    overrideForm.value = {
      max_pb: Number(cfg.buy_rules?.entry?.max_pb ?? 2.0),
      max_pe: Number(cfg.buy_rules?.entry?.max_pe ?? 20.0),
      market_pb_halt: Number(cfg.buy_rules?.entry?.market_pb_halt ?? 2.5),
      max_industry_pct: Number(cfg.buy_rules?.position_limits?.max_industry_pct ?? 3.0),
      max_total_position_pct: Number(cfg.buy_rules?.position_limits?.max_total_position_pct ?? 66.7),
      sell_method: cfg.sell_rules?.method === 'from_buy_pb' ? 'from_buy_pb' : 'from_1y_low',
    }
  } else {
    enableOverride.value = false
  }
  showRunDialog.value = true
}

const submitBacktest = async () => {
  if (!form.value.start_date || !form.value.end_date) {
    ElMessage.warning('请填写起止日期')
    return
  }
  submitting.value = true
  try {
    const paramsOverride = enableOverride.value
      ? {
          buy_rules: {
            entry: {
              max_pb: overrideForm.value.max_pb,
              max_pe: overrideForm.value.max_pe,
              market_pb_halt: overrideForm.value.market_pb_halt,
            },
            position_limits: {
              max_industry_pct: overrideForm.value.max_industry_pct,
              max_total_position_pct: overrideForm.value.max_total_position_pct,
            },
          },
          sell_rules: {
            method: overrideForm.value.sell_method,
          },
        }
      : null

    const res = await backtestService.runBacktest({
      strategy_id: form.value.strategy_id,
      name: form.value.name || undefined,
      start_date: form.value.start_date,
      end_date: form.value.end_date,
      init_cash: form.value.init_cash,
      rebalance_freq: form.value.rebalance_freq,
      data_mode: form.value.data_mode,
      params_override: paramsOverride,
      async_mode: true,
    })
    if (res.data.status === 'success') {
      showRunDialog.value = false
      ElMessage.success('回测任务已提交后台运行')
      await fetchList()
    }
  } catch (e: any) {
    ElMessage.error('提交失败: ' + userMessage(e, '请检查日期区间'))
  } finally {
    submitting.value = false
  }
}

const confirmDelete = async (bt: BacktestRecord) => {
  try {
    await ElMessageBox.confirm(`确定删除回测记录「${bt.name}」吗？`, '删除回测', { type: 'warning' })
  } catch {
    return
  }
  try {
    await backtestService.deleteBacktest(bt.id)
    ElMessage.success('已删除')
    compareIds.value = compareIds.value.filter(id => id !== bt.id)
    delete compareNavMap.value[bt.id]
    if (selectedId.value === bt.id) selectedId.value = null
    await fetchList()
    if (!selectedId.value && backtests.value[0]) {
      selectBacktest(backtests.value[0].id)
    }
  } catch (e: any) {
    ElMessage.error('删除失败: ' + userMessage(e, ''))
  }
}

const applyParamsToStrategy = async () => {
  const rec = selectedRecord.value
  const cfg = rec?.params?.config
  if (!rec || !cfg) return
  try {
    await ElMessageBox.confirm(
      `确定将回测「${rec.name}」的参数快照写入线上策略「${rec.strategy_id}」吗？`,
      '应用参数',
      { type: 'warning' },
    )
  } catch {
    return
  }
  try {
    const res = await strategyService.updateConfig(rec.strategy_id, { config: cfg as any })
    if (res.data.status === 'success') {
      ElMessage.success(`已更新策略「${rec.strategy_id}」配置（旧版已备份）`)
    }
  } catch (e: any) {
    ElMessage.error('应用失败: ' + userMessage(e, ''))
  }
}

const openDrawer = (row: any) => {
  drawerStock.value = { ts_code: row.ts_code, name: row.name, industry: row.industry }
  drawerVisible.value = true
}

// ECharts rendering
const renderDetailCharts = () => {
  if (!navChartRef.value || !ddChartRef.value) return
  if (navData.value.length === 0) {
    navChart?.clear()
    ddChart?.clear()
    return
  }
  if (!navChart) navChart = echarts.init(navChartRef.value)
  if (!ddChart) ddChart = echarts.init(ddChartRef.value)

  const colors = getChartColors()
  const axisCommon = buildAxisCommon()
  const initCash = selectedRecord.value?.init_cash ?? 1_000_000

  const dates = navData.value.map(r => r.date)
  const navVals = navData.value.map(r => Number(((r.total_nav / initCash) * 100).toFixed(2)))
  const bmVals = navData.value.map(r => (r.benchmark_nav != null ? Number(r.benchmark_nav.toFixed(2)) : null))
  const hasBm = bmVals.some(v => v !== null)
  const posPcts = navData.value.map(r => r.position_pct)
  const ddVals = navData.value.map(r => -(r.drawdown_pct ?? 0))

  const mainSeries: any[] = [
    {
      name: '策略净值',
      type: 'line',
      data: navVals,
      smooth: true,
      symbol: 'circle',
      symbolSize: 5,
      lineStyle: { width: 2.2 },
      areaStyle: { opacity: 0.1 },
      itemStyle: { color: colors.primaryColor },
    },
  ]
  if (hasBm) {
    mainSeries.push({
      name: detailResult.value.benchmark_name || '基准净值',
      type: 'line',
      data: bmVals,
      smooth: true,
      symbol: 'none',
      lineStyle: { width: 1.6, type: 'dashed' },
      itemStyle: { color: '#94a3b8' },
    })
  }

  navChart.setOption({
    backgroundColor: 'transparent',
    textStyle: { color: colors.textColor },
    tooltip: { trigger: 'axis', ...buildTooltipTheme() },
    legend: { right: 12, top: 4, ...buildLegendTheme() },
    grid: { left: 52, right: 24, top: 34, bottom: 24 },
    xAxis: { type: 'category', data: dates, boundaryGap: false, ...axisCommon },
    yAxis: { type: 'value', name: '净值(基准100)', scale: true, ...axisCommon },
    series: mainSeries,
  }, true)

  ddChart.setOption({
    backgroundColor: 'transparent',
    textStyle: { color: colors.textColor },
    tooltip: { trigger: 'axis', ...buildTooltipTheme() },
    legend: { right: 12, top: 2, ...buildLegendTheme() },
    grid: { left: 52, right: 50, top: 28, bottom: 26 },
    xAxis: { type: 'category', data: dates, boundaryGap: false, ...axisCommon },
    yAxis: [
      { type: 'value', name: '水下回撤%', max: 0, ...axisCommon, axisLabel: { ...axisCommon.axisLabel, formatter: '{value}%' } },
      { type: 'value', name: '仓位%', min: 0, max: 100, ...axisCommon, axisLabel: { ...axisCommon.axisLabel, formatter: '{value}%' } },
    ],
    series: [
      {
        name: '水下回撤%',
        type: 'line',
        data: ddVals,
        symbol: 'none',
        lineStyle: { width: 1.5 },
        areaStyle: { opacity: 0.18 },
        itemStyle: { color: '#f59e0b' },
      },
      {
        name: '仓位%',
        type: 'bar',
        yAxisIndex: 1,
        data: posPcts,
        barMaxWidth: 16,
        itemStyle: { color: 'rgba(48, 209, 88, 0.25)' },
      },
    ],
  }, true)
}

const renderCompareChart = () => {
  if (!compareChartRef.value || compareIds.value.length < 2) return
  if (!compareChart) compareChart = echarts.init(compareChartRef.value)

  const colors = getChartColors()
  const axisCommon = buildAxisCommon()
  const palette = ['#0a84ff', '#ff453a', '#30d158', '#f59e0b']

  const allDatesSet = new Set<string>()
  for (const id of compareIds.value) {
    for (const pt of compareNavMap.value[id] || []) allDatesSet.add(pt.date)
  }
  const dates = Array.from(allDatesSet).sort()

  const series = compareIds.value.map((id, idx) => {
    const bt = backtests.value.find(b => b.id === id)
    const initCash = bt?.init_cash ?? 1_000_000
    const lookup = new Map((compareNavMap.value[id] || []).map(p => [p.date, Number(((p.total_nav / initCash) * 100).toFixed(2))]))
    return {
      name: bt?.name || `#${id}`,
      type: 'line',
      connectNulls: true,
      smooth: true,
      symbol: 'none',
      lineStyle: { width: 2.2 },
      itemStyle: { color: palette[idx % palette.length] },
      data: dates.map(d => lookup.get(d) ?? null),
    }
  })

  compareChart.setOption({
    backgroundColor: 'transparent',
    textStyle: { color: colors.textColor },
    tooltip: { trigger: 'axis', ...buildTooltipTheme() },
    legend: { right: 12, top: 4, ...buildLegendTheme() },
    grid: { left: 52, right: 24, top: 36, bottom: 28 },
    xAxis: { type: 'category', data: dates, boundaryGap: false, ...axisCommon },
    yAxis: { type: 'value', name: '净值(基准100)', scale: true, ...axisCommon },
    series,
  }, true)
}

const onResize = () => {
  navChart?.resize()
  ddChart?.resize()
  compareChart?.resize()
}

watch(() => route.query.strategy, (q) => {
  if (typeof q === 'string' && q) {
    openRunDialog(q)
  }
})

onMounted(async () => {
  window.addEventListener('resize', onResize)
  themeObserver = new MutationObserver(() => {
    if (compareMode.value) renderCompareChart()
    else renderDetailCharts()
  })
  themeObserver.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] })

  await Promise.all([fetchDataRange(), fetchStrategies(), fetchList()])
  if (backtests.value[0] && !selectedId.value) {
    selectBacktest(backtests.value[0].id)
  }
  if (typeof route.query.strategy === 'string' && route.query.strategy) {
    openRunDialog(route.query.strategy)
  }
})

onActivated(() => {
  nextTick().then(onResize)
})

onUnmounted(() => {
  stopPolling()
  window.removeEventListener('resize', onResize)
  themeObserver?.disconnect()
  navChart?.dispose()
  ddChart?.dispose()
  compareChart?.dispose()
})
</script>

<style scoped>
.bt-page {
  display: flex;
  flex-direction: column;
  gap: 12px;
  height: 100%;
  min-height: 0;
}

.bt-topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.bt-topbar-left,
.bt-topbar-right {
  display: flex;
  align-items: center;
  gap: 8px;
}

.bt-range-pill {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 4px 11px;
  border-radius: 999px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  font-size: 12px;
  color: var(--text-secondary);
}
.bt-dot { width: 7px; height: 7px; border-radius: 50%; }
.dot-pit { background: var(--success-color); }
.dot-legacy { background: #f59e0b; }

.bt-running-bar {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 10px 14px;
  border-radius: 10px;
  background: rgba(10, 132, 255, 0.10);
  border: 1px solid rgba(10, 132, 255, 0.30);
}
.bt-run-info { display: flex; flex-direction: column; gap: 2px; min-width: 180px; }
.bt-run-title { font-size: 12.5px; font-weight: 600; color: var(--text-color); }
.bt-run-msg { font-size: 11.5px; color: var(--text-secondary); }

.bt-layout {
  display: flex;
  gap: 12px;
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.bt-history {
  width: 248px;
  flex-shrink: 0;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
}

.bt-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-color);
}
.bt-panel-title {
  font-size: 12px;
  font-weight: 700;
  color: var(--text-secondary);
  letter-spacing: 0.04em;
}

.bt-hist-item {
  padding: 10px 12px;
  cursor: pointer;
  border-left: 3px solid transparent;
  border-bottom: 1px solid var(--border-color);
  transition: background 0.15s;
}
.bt-hist-item:hover { background: rgba(128, 128, 128, 0.06); }
.bt-hist-item.active {
  border-left-color: var(--primary-color);
  background: rgba(10, 132, 255, 0.08);
}
.bt-hist-item.compared {
  border-left-color: #f59e0b;
  background: rgba(245, 158, 11, 0.08);
}

.bt-hist-head {
  display: flex;
  align-items: center;
  gap: 6px;
}
.bt-hist-name {
  flex: 1;
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-color);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.bt-hist-ops {
  display: flex;
  gap: 3px;
  opacity: 0.45;
  transition: opacity 0.15s;
}
.bt-hist-item:hover .bt-hist-ops { opacity: 1; }
.icon-btn {
  border: none;
  background: transparent;
  color: var(--text-secondary);
  cursor: pointer;
  padding: 0 4px;
  font-size: 13px;
  line-height: 1;
}
.icon-btn:hover { color: var(--primary-color); }
.icon-btn.danger:hover { color: var(--danger-color); }

.bt-hist-dates {
  font-size: 11px;
  color: var(--text-muted);
  margin: 3px 0 4px;
}
.bt-hist-metrics,
.bt-hist-status {
  display: flex;
  align-items: center;
  gap: 8px;
}
.ret-val { font-size: 13px; font-weight: 700; }
.dd-val { font-size: 11px; color: var(--text-secondary); }
.mode-tag {
  margin-left: auto;
  font-size: 10px;
  font-weight: 700;
  padding: 1px 5px;
  border-radius: 4px;
  background: rgba(48, 209, 88, 0.15);
  color: var(--success-color);
}

.bt-detail {
  flex: 1;
  min-width: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding-bottom: 16px;
}

.bt-empty-box {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  min-height: 360px;
}

.bt-kpi-6 {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 8px;
}

.dcs-kpi-card {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 10px;
  padding: 11px 12px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.kpi-warn { border-top: 2px solid #f59e0b; }
.dcs-kpi-head { display: flex; justify-content: space-between; align-items: center; gap: 4px; }
.dcs-kpi-label { font-size: 11px; font-weight: 600; color: var(--text-secondary); }
.dcs-pill { font-size: 10px; padding: 1px 6px; border-radius: 999px; }
.pill-info { background: rgba(10, 132, 255, 0.14); color: var(--primary-color); }
.dcs-kpi-primary { font-size: 19px; font-weight: 700; color: var(--text-color); line-height: 1.2; }
.dcs-kpi-foot { margin: 0; font-size: 11px; color: var(--text-secondary); }

.positive { color: var(--danger-color); }
.negative { color: var(--success-color); }
.text-warn { color: #f59e0b; }

.bt-card {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  overflow: hidden;
  flex-shrink: 0;
}

.bt-meta-tags { display: flex; gap: 6px; }
.bt-chart-main { height: 240px; padding: 6px 8px 0; }
.bt-chart-sub { height: 145px; padding: 0 8px 6px; border-top: 1px dashed var(--border-color); }

.bt-tab-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-color);
}
.bt-tab-tools { display: flex; align-items: center; gap: 8px; }

.bt-ind-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-color);
}
.bt-ind-chip {
  font-size: 11.5px;
  padding: 3px 8px;
  border-radius: 6px;
  background: rgba(128, 128, 128, 0.08);
  color: var(--text-secondary);
}

.bt-params-box { padding: 14px; }
.bt-json-pre {
  margin: 0;
  max-height: 320px;
  overflow: auto;
  padding: 12px;
  border-radius: 8px;
  background: rgba(128, 128, 128, 0.08);
  font-family: 'SF Mono', 'Menlo', ui-monospace, monospace;
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-color);
}

.bt-quick-dates { display: flex; gap: 6px; flex-wrap: wrap; }
.bt-override-box {
  margin-top: 10px;
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px dashed var(--border-color);
}
.bt-override-grid {
  margin-top: 10px;
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}
.bt-ov-field { display: flex; flex-direction: column; gap: 4px; }
.bt-ov-field label { font-size: 11px; color: var(--text-secondary); }

.stock-link-btn {
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
  border: none;
  background: transparent;
  padding: 0;
  cursor: pointer;
}
.stock-name { font-size: 12.5px; font-weight: 600; color: var(--text-color); }
.stock-link-btn:hover .stock-name { color: var(--primary-color); text-decoration: underline; }
.stock-code { font-size: 11px; color: var(--primary-color); }

.mono {
  font-family: 'SF Mono', 'Menlo', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}
.muted { color: var(--text-secondary); font-size: 11.5px; }

@media (max-width: 1200px) {
  .bt-kpi-6 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 900px) {
  .bt-layout { flex-direction: column; overflow: visible; }
  .bt-history { width: 100%; max-height: 220px; }
}
</style>
