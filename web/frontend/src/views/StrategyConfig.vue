<template>
  <div class="sc-page" v-loading="loading">
    <!-- ── 顶部策略切换条与跨模块边界说明 ── -->
    <div class="sc-intro-bar">
      <div class="sc-intro-left">
        <div class="ui-seg" role="tablist" aria-label="策略选择">
          <button
            v-for="s in strategies"
            :key="s.id"
            type="button"
            role="tab"
            class="ui-seg-btn"
            :class="{ 'is-active': s.id === currentStrategyId }"
            @click="switchStrategy(s.id)"
          >
            <span class="sc-dot" :class="s.status === 'active' ? 'dot-active' : 'dot-paused'" />
            {{ s.name }}
          </button>
        </div>
        <el-button size="small" plain @click="openCloneDialog">
          <el-icon><CopyDocument /></el-icon> 克隆策略
        </el-button>
        <el-button
          v-if="strategy"
          size="small"
          plain
          @click="toggleStatus"
        >
          {{ strategy.status === 'active' ? '暂停策略' : '启用策略' }}
        </el-button>
        <el-button
          v-if="strategy && strategy.id !== 'dashu_v1'"
          size="small"
          type="danger"
          plain
          @click="confirmDeleteStrategy"
        >
          删除
        </el-button>
      </div>

      <div class="sc-intro-right">
        <button type="button" class="sc-link-btn" @click="$router.push('/system-settings/strategy')">
          全局打分与行业锚点 →
        </button>
        <button type="button" class="sc-link-btn" @click="goBacktestWithStrategy">
          用此策略回测 →
        </button>
        <el-button size="small" plain @click="openYamlDrawer">
          <el-icon><Document /></el-icon> 原始 YAML
        </el-button>
      </div>
    </div>

    <!-- ── 吸顶待保存变更栏 ── -->
    <div v-if="hasChanges" class="sc-dirty-bar">
      <div class="sc-dirty-left">
        <span class="sc-dirty-dot" />
        <span>当前有 <strong>{{ changedSections.length }}</strong> 处未保存修改：{{ changedSections.join('、') }}</span>
      </div>
      <div class="sc-dirty-actions">
        <el-button size="small" @click="resetDraft">撤销修改</el-button>
        <el-button size="small" type="warning" plain :loading="previewLoading" @click="runDryPreview">
          <el-icon><DataAnalysis /></el-icon> 试算对操作建议的影响
        </el-button>
        <el-button size="small" type="primary" :loading="saving" @click="saveStructuredConfig">
          保存配置
        </el-button>
      </div>
    </div>

    <!-- ── 顶部 3 列 KPI 概览卡 ── -->
    <div class="sc-grid-3">
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">入场估值与大盘熔断</span>
          <span :class="['dcs-pill', marketHaltedPreview ? 'pill-danger' : 'pill-ok']">
            {{ linkedGlobal.market_pb != null ? `当前大盘 PB ${linkedGlobal.market_pb.toFixed(2)}` : '规则就绪' }}
          </span>
        </div>
        <div class="dcs-kpi-primary mono">
          PB &lt; {{ draft.buy_rules.entry.max_pb }} · PE &lt; {{ draft.buy_rules.entry.max_pe }}
        </div>
        <div class="dcs-kpi-meta">
          大盘暂停线 <strong class="mono">{{ draft.buy_rules.entry.market_pb_halt }}</strong>
          <template v-if="draft.buy_rules.entry.min_score != null">
            · 最低分 <strong class="mono">{{ draft.buy_rules.entry.min_score }}</strong>
          </template>
        </div>
        <p class="dcs-kpi-foot">
          {{ marketHaltedPreview ? '当前大盘高于暂停线，新买入信号将被熔断' : '当前处于允许建仓区间' }} ·
          全局优选池门槛 {{ linkedGlobal.min_total_score }} 分（PB {{ linkedGlobal.pb_anchor_count }} / PE {{ linkedGlobal.pe_anchor_count }} 行业锚）
        </p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">仓位与分散纪律</span>
          <span class="dcs-pill pill-info">
            至少 {{ draft.buy_rules.position_limits.min_portfolio_count }} 只
          </span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ draft.buy_rules.position_limits.max_industry_pct }}% / {{ draft.buy_rules.position_limits.max_total_position_pct }}%
          <small>单行业 / 总仓位上限</small>
        </div>
        <div class="dcs-kpi-meta">
          分批加仓：偏高(&gt;{{ draft.buy_rules.batch.high_pb_threshold }})跌 <strong class="mono">{{ draft.buy_rules.batch.high_pb_drop_pct }}%</strong> ·
          偏低跌 <strong class="mono">{{ draft.buy_rules.batch.low_pb_drop_pct }}%</strong>
        </div>
        <p class="dcs-kpi-foot">
          策略引擎与回测中心严格受此上限控制（全局总览参考区间 PB {{ linkedGlobal.pb_bottom }}~{{ linkedGlobal.pb_average }}）
        </p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">止盈卖出机制</span>
          <span :class="['dcs-pill', hasChanges ? 'pill-warn' : 'pill-neutral']">
            {{ draft.sell_rules.method === 'from_1y_low' ? '一年低点阶梯' : '买入 PB 分桶' }}
          </span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ activeSellThresholds.length }} 档止盈
          <small>首档 +{{ firstSellRise }}%</small>
        </div>
        <div class="dcs-kpi-meta">
          不追涨 <strong class="mono">{{ draft.other_rules.no_chase_rise ? `开启(≤+${draft.other_rules.max_chase_rise_pct ?? 50}%)` : '关闭' }}</strong> ·
          卖出再配置 <strong class="mono">{{ draft.other_rules.reinvest_sell_proceeds ? '开启' : '关闭' }}</strong>
        </div>
        <p class="dcs-kpi-foot">
          更新于 {{ strategy?.updated_at || '—' }} ·
          <button v-if="hasBackup" type="button" class="inline-link" @click="rollbackConfig('backup')">回滚上一版</button>
          <span v-if="hasBackup"> · </span>
          <button type="button" class="inline-link" @click="rollbackConfig('default')">恢复默认</button>
        </p>
      </article>
    </div>

    <!-- ── 主工作区：左表单编辑 + 右实时推演 ── -->
    <div class="sc-workspace">
      <div class="sc-left">
        <!-- 面板 1：入场与仓位 -->
        <section class="sc-panel">
          <div class="sc-panel-head">
            <div>
              <h3 class="sc-panel-title">买入条件与仓位边界</h3>
              <p class="sc-panel-sub">控制新建仓估值红线、大盘过热熔断以及行业/总仓位风控</p>
            </div>
            <el-button size="small" plain :loading="previewLoading" @click="runDryPreview">
              <el-icon><DataAnalysis /></el-icon> 试算影响
            </el-button>
          </div>
          <div class="sc-form-grid">
            <div class="sc-field">
              <label>入场 PB 上限</label>
              <el-input-number v-model="draft.buy_rules.entry.max_pb" :min="0.1" :max="20" :step="0.1" :precision="2" size="small" />
              <span class="sc-hint">个股 PB 须严格小于此值</span>
            </div>
            <div class="sc-field">
              <label>入场 PE(TTM) 上限</label>
              <el-input-number v-model="draft.buy_rules.entry.max_pe" :min="1" :max="200" :step="1" :precision="1" size="small" />
              <span class="sc-hint">亏损股(PE≤0)自动拦截</span>
            </div>
            <div class="sc-field">
              <label>全市场 PB 暂停线</label>
              <el-input-number v-model="draft.buy_rules.entry.market_pb_halt" :min="0.5" :max="10" :step="0.1" :precision="2" size="small" />
              <span class="sc-hint">大盘 PB 超线即停止全部买入</span>
            </div>
            <div class="sc-field">
              <label>单行业仓位上限 (%)</label>
              <el-input-number v-model="draft.buy_rules.position_limits.max_industry_pct" :min="0.5" :max="50" :step="0.5" :precision="1" size="small" />
              <span class="sc-hint">大数原著标准 3.0%</span>
            </div>
            <div class="sc-field">
              <label>总仓位上限 (%)</label>
              <el-input-number v-model="draft.buy_rules.position_limits.max_total_position_pct" :min="10" :max="100" :step="1" :precision="1" size="small" />
              <span class="sc-hint">原著 2/3 仓位（66.7%）</span>
            </div>
            <div class="sc-field">
              <label>最低分散持股数 (只)</label>
              <el-input-number v-model="draft.buy_rules.position_limits.min_portfolio_count" :min="5" :max="200" :step="5" :precision="0" size="small" />
              <span class="sc-hint">保证大数定律抽样覆盖</span>
            </div>
          </div>
          <div v-if="validationError" class="sc-inline-error">{{ validationError }}</div>
        </section>

        <!-- 面板 2：分批建仓 & 纪律开关 -->
        <section class="sc-panel">
          <div class="sc-panel-head">
            <div>
              <h3 class="sc-panel-title">分批加仓与交易纪律</h3>
              <p class="sc-panel-sub">控制已持仓标的的下跌补仓触发条件，以及不追涨、卖出资金再配置规则</p>
            </div>
          </div>
          <div class="sc-form-grid">
            <div class="sc-field">
              <label>偏高入场 PB 分界线</label>
              <el-input-number v-model="draft.buy_rules.batch.high_pb_threshold" :min="0.2" :max="10" :step="0.1" :precision="2" size="small" />
              <span class="sc-hint">PB 高于此值按更严跌幅加仓</span>
            </div>
            <div class="sc-field">
              <label>偏高入场加仓跌幅 (%)</label>
              <el-input-number v-model="draft.buy_rules.batch.high_pb_drop_pct" :min="1" :max="80" :step="1" :precision="0" size="small" />
              <span class="sc-hint">较持仓成本价下跌触发</span>
            </div>
            <div class="sc-field">
              <label>偏低入场加仓跌幅 (%)</label>
              <el-input-number v-model="draft.buy_rules.batch.low_pb_drop_pct" :min="1" :max="80" :step="1" :precision="0" size="small" />
              <span class="sc-hint">低估区间可更密分批补仓</span>
            </div>
          </div>

          <div class="sc-switches">
            <div class="sc-switch-item">
              <div>
                <div class="sc-sw-title">不追涨（离一年低点涨幅过滤）</div>
                <div class="sc-sw-desc">新买入候选若已距一年低点上涨超过设定阈值则拦截（引擎实际生效）</div>
              </div>
              <div class="sc-sw-ctrl">
                <el-input-number
                  v-if="draft.other_rules.no_chase_rise"
                  v-model="draft.other_rules.max_chase_rise_pct"
                  :min="10"
                  :max="200"
                  :step="5"
                  :precision="0"
                  size="small"
                  style="width: 96px"
                />
                <span v-if="draft.other_rules.no_chase_rise" class="sc-sw-unit">%</span>
                <el-switch v-model="draft.other_rules.no_chase_rise" />
              </div>
            </div>

            <div class="sc-switch-item">
              <div>
                <div class="sc-sw-title">卖出资金立即再配置</div>
                <div class="sc-sw-desc">同一轮决策中将预估止盈卖出回笼资金计入后续低估买入预算（引擎实际生效）</div>
              </div>
              <el-switch v-model="draft.other_rules.reinvest_sell_proceeds" />
            </div>

            <div class="sc-switch-item">
              <div>
                <div class="sc-sw-title">不止损纪律（估值合理持续持有）</div>
                <div class="sc-sw-desc">大数核心原则声明：策略引擎不生成止损卖出信号，下跌仅触发分批加仓判断</div>
              </div>
              <el-switch v-model="draft.other_rules.no_stop_loss" />
            </div>
          </div>
        </section>

        <!-- 面板 3：止盈卖出阈值（双模式完整可编辑） -->
        <section class="sc-panel">
          <div class="sc-panel-head">
            <div>
              <h3 class="sc-panel-title">止盈卖出阈值</h3>
              <p class="sc-panel-sub">两种卖出模式均支持直接可视化编辑，互不破坏另一套方案参数</p>
            </div>
            <div class="ui-seg ui-seg--sm" role="tablist">
              <button
                type="button"
                class="ui-seg-btn"
                :class="{ 'is-active': draft.sell_rules.method === 'from_1y_low' }"
                @click="draft.sell_rules.method = 'from_1y_low'"
              >从一年低点涨幅</button>
              <button
                type="button"
                class="ui-seg-btn"
                :class="{ 'is-active': draft.sell_rules.method === 'from_buy_pb' }"
                @click="draft.sell_rules.method = 'from_buy_pb'"
              >按买入时 PB 分桶</button>
            </div>
          </div>

          <!-- 模式 A：from_1y_low -->
          <div v-if="draft.sell_rules.method === 'from_1y_low'" class="sc-sell-wrap">
            <el-table :data="draft.sell_rules.from_1y_low.thresholds" size="small" border>
              <el-table-column label="档位" width="66" align="center">
                <template #default="{ $index }"><span class="mono">#{{ $index + 1 }}</span></template>
              </el-table-column>
              <el-table-column label="离一年低点涨幅 (%)" min-width="150">
                <template #default="{ row }">
                  <el-input-number v-model="row.rise_pct" :min="10" :max="2000" :step="25" :precision="0" size="small" style="width: 130px" />
                </template>
              </el-table-column>
              <el-table-column label="当次卖出比例 (%)" min-width="140">
                <template #default="{ row }">
                  <el-input-number
                    :model-value="Math.round((row.sell_ratio || 0.5) * 100)"
                    @update:model-value="(v: number | undefined) => { row.sell_ratio = Number(((v ?? 50) / 100).toFixed(2)) }"
                    :min="5"
                    :max="100"
                    :step="5"
                    :precision="0"
                    size="small"
                    style="width: 110px"
                  />
                </template>
              </el-table-column>
              <el-table-column label="操作" width="70" align="center">
                <template #default="{ $index }">
                  <el-button
                    link
                    type="danger"
                    size="small"
                    :disabled="draft.sell_rules.from_1y_low.thresholds.length <= 1"
                    @click="removeLowThreshold($index)"
                  >删除</el-button>
                </template>
              </el-table-column>
            </el-table>
            <el-button size="small" plain type="primary" style="margin-top: 10px" @click="addLowThreshold">
              <el-icon><Plus /></el-icon> 添加止盈档位
            </el-button>
          </div>

          <!-- 模式 B：from_buy_pb -->
          <div v-else class="sc-sell-wrap">
            <el-table :data="draft.sell_rules.from_buy_pb.thresholds" size="small" border>
              <el-table-column label="买入 PB 上限 (≤)" min-width="130">
                <template #default="{ row }">
                  <el-input-number v-model="row.buy_pb_max" :min="0.2" :max="10" :step="0.1" :precision="2" size="small" style="width: 115px" />
                </template>
              </el-table-column>
              <el-table-column label="较成本涨幅触发 (%)" min-width="145">
                <template #default="{ row }">
                  <el-input-number v-model="row.rise_pct" :min="10" :max="1000" :step="10" :precision="0" size="small" style="width: 120px" />
                </template>
              </el-table-column>
              <el-table-column label="卖出比例 (%)" min-width="125">
                <template #default="{ row }">
                  <el-input-number
                    :model-value="Math.round((row.sell_ratio || 0.5) * 100)"
                    @update:model-value="(v: number | undefined) => { row.sell_ratio = Number(((v ?? 50) / 100).toFixed(2)) }"
                    :min="5"
                    :max="100"
                    :step="5"
                    :precision="0"
                    size="small"
                    style="width: 105px"
                  />
                </template>
              </el-table-column>
              <el-table-column label="操作" width="70" align="center">
                <template #default="{ $index }">
                  <el-button
                    link
                    type="danger"
                    size="small"
                    :disabled="draft.sell_rules.from_buy_pb.thresholds.length <= 1"
                    @click="removePbThreshold($index)"
                  >删除</el-button>
                </template>
              </el-table-column>
            </el-table>
            <el-button size="small" plain type="primary" style="margin-top: 10px" @click="addPbThreshold">
              <el-icon><Plus /></el-icon> 添加 PB 分桶档位
            </el-button>
          </div>
        </section>
      </div>

      <!-- ── 右侧：实时规则推演 + Dry-run 试算结果 ── -->
      <aside class="sc-right">
        <!-- 1. 止盈阶梯模拟 -->
        <section class="sc-sim-card">
          <div class="sc-sim-head">
            <span class="sc-sim-title">止盈阶梯模拟</span>
            <span class="sc-sim-sub">假设初始持仓 10,000 股</span>
          </div>
          <div class="sc-ladder">
            <div v-for="(step, idx) in sellSimulation" :key="idx" class="sc-ladder-item">
              <div class="sc-ladder-top">
                <span class="mono sc-ladder-label">{{ step.triggerLabel }}</span>
                <span class="mono sc-ladder-sell">卖 {{ step.soldShares.toLocaleString() }} 股 ({{ step.sellPct }}%)</span>
              </div>
              <div class="sc-ladder-bar">
                <div class="sc-ladder-fill" :style="{ width: `${step.remainPct}%` }" />
              </div>
              <div class="sc-ladder-foot">
                剩余 <strong class="mono">{{ step.remainShares.toLocaleString() }}</strong> 股（{{ step.remainPct.toFixed(1) }}%）
              </div>
            </div>
          </div>
        </section>

        <!-- 2. 分批加仓模拟 -->
        <section class="sc-sim-card">
          <div class="sc-sim-head">
            <span class="sc-sim-title">分批加仓价格阶梯</span>
            <span class="sc-sim-sub">以首买价 ¥10.00 为例</span>
          </div>
          <div class="sc-batch-compare">
            <div class="sc-batch-col">
              <div class="sc-batch-col-title">偏低入场 (PB ≤ {{ draft.buy_rules.batch.high_pb_threshold }})</div>
              <div v-for="(lvl, i) in lowPbBatchPrices" :key="i" class="sc-batch-row mono">
                <span>第 {{ i + 1 }} 批</span>
                <span>¥{{ lvl.price.toFixed(2) }}</span>
                <span class="muted">-{{ lvl.dropPct }}%</span>
              </div>
            </div>
            <div class="sc-batch-col">
              <div class="sc-batch-col-title">偏高入场 (PB &gt; {{ draft.buy_rules.batch.high_pb_threshold }})</div>
              <div v-for="(lvl, i) in highPbBatchPrices" :key="i" class="sc-batch-row mono">
                <span>第 {{ i + 1 }} 批</span>
                <span>¥{{ lvl.price.toFixed(2) }}</span>
                <span class="muted">-{{ lvl.dropPct }}%</span>
              </div>
            </div>
          </div>
        </section>

        <!-- 3. Dry-run 试算对比结果 -->
        <section class="sc-sim-card" v-if="previewResult">
          <div class="sc-sim-head">
            <span class="sc-sim-title">新参数 Dry-run 影响试算</span>
            <span class="sc-sim-sub">{{ previewResult.account_name || '当前账户' }} · 不落库</span>
          </div>
          <div class="sc-preview-grid">
            <div class="sc-pv-box">
              <div class="sc-pv-label">买入建议</div>
              <div class="sc-pv-val mono">
                {{ previewResult.current.buy_decisions }} →
                <strong class="text-buy">{{ previewResult.preview.buy_decisions }}</strong>
              </div>
            </div>
            <div class="sc-pv-box">
              <div class="sc-pv-label">卖出建议</div>
              <div class="sc-pv-val mono">
                {{ previewResult.current.sell_decisions }} →
                <strong class="text-sell">{{ previewResult.preview.sell_decisions }}</strong>
              </div>
            </div>
            <div class="sc-pv-box">
              <div class="sc-pv-label">买入候选</div>
              <div class="sc-pv-val mono">
                {{ previewResult.current.buy_candidates }} →
                <strong>{{ previewResult.preview.buy_candidates }}</strong>
              </div>
            </div>
            <div class="sc-pv-box">
              <div class="sc-pv-label">预计仓位</div>
              <div class="sc-pv-val mono">
                {{ previewResult.current.projected_position_pct }}% →
                <strong>{{ previewResult.preview.projected_position_pct }}%</strong>
              </div>
            </div>
          </div>
          <div class="sc-diff-list" v-if="previewResult.diff.added.length || previewResult.diff.removed.length">
            <div v-for="item in previewResult.diff.added.slice(0, 6)" :key="'add-' + item.ts_code" class="sc-diff-row is-add">
              + 新增 {{ item.action === 'BUY' ? '买入' : '卖出' }} {{ item.name }} ({{ item.ts_code }}) {{ item.quantity }}股
            </div>
            <div v-for="item in previewResult.diff.removed.slice(0, 6)" :key="'rm-' + item.ts_code" class="sc-diff-row is-rm">
              - 移除 {{ item.action === 'BUY' ? '买入' : '卖出' }} {{ item.name }} ({{ item.ts_code }})
            </div>
          </div>
          <div v-else class="sc-diff-empty">可执行买卖清单与当前线上配置一致</div>
        </section>

        <!-- 快捷保存区 -->
        <div class="sc-save-footer">
          <el-button type="primary" style="flex: 1" :disabled="!hasChanges || !!validationError" :loading="saving" @click="saveStructuredConfig">
            保存策略配置
          </el-button>
          <el-button plain :loading="previewLoading" @click="runDryPreview">
            影响试算
          </el-button>
        </div>
      </aside>
    </div>

    <!-- ── 原始 YAML 高级抽屉 ── -->
    <el-drawer v-model="yamlDrawerVisible" title="高级模式 — 原始 YAML 编辑" size="560px">
      <el-alert
        type="warning"
        :closable="false"
        show-icon
        title="保存前将执行完整 Schema 校验、并发冲突检测并自动备份 .bak。"
        style="margin-bottom: 12px"
      />
      <el-input
        v-model="rawYamlDraft"
        type="textarea"
        :rows="26"
        class="yaml-editor"
      />
      <template #footer>
        <el-button @click="yamlDrawerVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="saveRawYaml">校验并保存 YAML</el-button>
      </template>
    </el-drawer>

    <!-- ── 克隆策略弹窗 ── -->
    <el-dialog v-model="cloneDialogVisible" title="克隆新建策略" width="440px">
      <el-form label-width="90px">
        <el-form-item label="源策略">
          <el-input :model-value="strategy?.name || currentStrategyId" disabled />
        </el-form-item>
        <el-form-item label="新策略 ID">
          <el-input v-model="cloneForm.new_id" placeholder="如 dashu_conservative" />
        </el-form-item>
        <el-form-item label="策略名称">
          <el-input v-model="cloneForm.name" placeholder="如 大数稳健版" />
        </el-form-item>
        <el-form-item label="说明">
          <el-input v-model="cloneForm.description" type="textarea" :rows="2" placeholder="可选" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="cloneDialogVisible = false">取消</el-button>
        <el-button type="primary" :loading="cloning" @click="submitClone">创建策略</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onActivated } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { CopyDocument, Document, Plus, DataAnalysis } from '@element-plus/icons-vue'
import { storeToRefs } from 'pinia'
import { useAccountStore } from '../stores/account'
import {
  strategyService,
  type Strategy,
  type StrategyConfigObject,
  type LinkedGlobalParams,
} from '../services/strategy'
import { userMessage } from '../api'

defineOptions({ name: 'StrategyConfig' })

const router = useRouter()
const accountStore = useAccountStore()
const { currentAccountId } = storeToRefs(accountStore)

const loading = ref(false)
const saving = ref(false)
const previewLoading = ref(false)
const cloning = ref(false)

const strategies = ref<Strategy[]>([])
const currentStrategyId = ref('dashu_v1')
const strategy = ref<Strategy | null>(null)
const configHash = ref('')
const hasBackup = ref(false)
const configYaml = ref('')
const rawYamlDraft = ref('')
const yamlDrawerVisible = ref(false)
const cloneDialogVisible = ref(false)

const cloneForm = ref({ new_id: '', name: '', description: '' })

const linkedGlobal = ref<LinkedGlobalParams>({
  pb_bottom: 1.0,
  pb_average: 2.5,
  max_position_pct: 95,
  min_total_score: 70,
  pb_anchor_count: 0,
  pe_anchor_count: 0,
  market_pb: null,
  market_pb_date: null,
})

const createDefaultConfig = (): StrategyConfigObject => ({
  buy_rules: {
    entry: { max_pb: 2.0, max_pe: 20.0, market_pb_halt: 2.5, min_score: null },
    batch: { high_pb_threshold: 1.5, high_pb_drop_pct: 20, low_pb_drop_pct: 10 },
    position_limits: { max_industry_pct: 3.0, max_total_position_pct: 66.7, min_portfolio_count: 30 },
  },
  sell_rules: {
    method: 'from_1y_low',
    from_1y_low: {
      thresholds: [
        { rise_pct: 100, sell_ratio: 0.5 },
        { rise_pct: 200, sell_ratio: 0.5 },
        { rise_pct: 400, sell_ratio: 0.5 },
      ],
    },
    from_buy_pb: {
      thresholds: [
        { buy_pb_max: 1.0, rise_pct: 100, sell_ratio: 0.5 },
        { buy_pb_max: 1.5, rise_pct: 75, sell_ratio: 0.5 },
        { buy_pb_max: 2.0, rise_pct: 50, sell_ratio: 0.5 },
      ],
    },
  },
  other_rules: {
    no_stop_loss: true,
    no_chase_rise: true,
    max_chase_rise_pct: 50,
    reinvest_sell_proceeds: true,
  },
})

const normalizeConfig = (raw: any): StrategyConfigObject => {
  const def = createDefaultConfig()
  if (!raw || typeof raw !== 'object') return def
  return {
    strategy: raw.strategy ? { ...raw.strategy } : undefined,
    buy_rules: {
      entry: {
        max_pb: Number(raw.buy_rules?.entry?.max_pb ?? def.buy_rules.entry.max_pb),
        max_pe: Number(raw.buy_rules?.entry?.max_pe ?? def.buy_rules.entry.max_pe),
        market_pb_halt: Number(raw.buy_rules?.entry?.market_pb_halt ?? def.buy_rules.entry.market_pb_halt),
        min_score: raw.buy_rules?.entry?.min_score != null ? Number(raw.buy_rules.entry.min_score) : null,
      },
      batch: {
        high_pb_threshold: Number(raw.buy_rules?.batch?.high_pb_threshold ?? def.buy_rules.batch.high_pb_threshold),
        high_pb_drop_pct: Number(raw.buy_rules?.batch?.high_pb_drop_pct ?? def.buy_rules.batch.high_pb_drop_pct),
        low_pb_drop_pct: Number(raw.buy_rules?.batch?.low_pb_drop_pct ?? def.buy_rules.batch.low_pb_drop_pct),
      },
      position_limits: {
        max_industry_pct: Number(raw.buy_rules?.position_limits?.max_industry_pct ?? def.buy_rules.position_limits.max_industry_pct),
        max_total_position_pct: Number(raw.buy_rules?.position_limits?.max_total_position_pct ?? def.buy_rules.position_limits.max_total_position_pct),
        min_portfolio_count: Number(raw.buy_rules?.position_limits?.min_portfolio_count ?? def.buy_rules.position_limits.min_portfolio_count),
      },
    },
    sell_rules: {
      method: raw.sell_rules?.method === 'from_buy_pb' ? 'from_buy_pb' : 'from_1y_low',
      from_1y_low: {
        thresholds: Array.isArray(raw.sell_rules?.from_1y_low?.thresholds) && raw.sell_rules.from_1y_low.thresholds.length
          ? raw.sell_rules.from_1y_low.thresholds.map((t: any) => ({
              rise_pct: Number(t.rise_pct ?? 100),
              sell_ratio: Number(t.sell_ratio ?? 0.5),
            }))
          : def.sell_rules.from_1y_low.thresholds,
      },
      from_buy_pb: {
        thresholds: Array.isArray(raw.sell_rules?.from_buy_pb?.thresholds) && raw.sell_rules.from_buy_pb.thresholds.length
          ? raw.sell_rules.from_buy_pb.thresholds.map((t: any) => ({
              buy_pb_max: Number(t.buy_pb_max ?? 1.5),
              rise_pct: Number(t.rise_pct ?? 75),
              sell_ratio: Number(t.sell_ratio ?? 0.5),
            }))
          : def.sell_rules.from_buy_pb.thresholds,
      },
    },
    other_rules: {
      no_stop_loss: Boolean(raw.other_rules?.no_stop_loss ?? true),
      no_chase_rise: Boolean(raw.other_rules?.no_chase_rise ?? true),
      max_chase_rise_pct: Number(raw.other_rules?.max_chase_rise_pct ?? 50),
      reinvest_sell_proceeds: Boolean(raw.other_rules?.reinvest_sell_proceeds ?? true),
    },
  }
}

const original = ref<StrategyConfigObject>(createDefaultConfig())
const draft = ref<StrategyConfigObject>(createDefaultConfig())
const previewResult = ref<any>(null)

const changedSections = computed(() => {
  const list: string[] = []
  if (JSON.stringify(draft.value.buy_rules.entry) !== JSON.stringify(original.value.buy_rules.entry)) list.push('入场估值')
  if (JSON.stringify(draft.value.buy_rules.position_limits) !== JSON.stringify(original.value.buy_rules.position_limits)) list.push('仓位上限')
  if (JSON.stringify(draft.value.buy_rules.batch) !== JSON.stringify(original.value.buy_rules.batch)) list.push('分批加仓')
  if (JSON.stringify(draft.value.sell_rules) !== JSON.stringify(original.value.sell_rules)) list.push('止盈卖出')
  if (JSON.stringify(draft.value.other_rules) !== JSON.stringify(original.value.other_rules)) list.push('交易纪律')
  return list
})

const hasChanges = computed(() => changedSections.value.length > 0)

const validationError = computed(() => {
  const b = draft.value.buy_rules
  if (b.batch.high_pb_threshold > b.entry.max_pb) {
    return `偏高入场 PB 阈值 (${b.batch.high_pb_threshold}) 不能大于入场 PB 上限 (${b.entry.max_pb})`
  }
  if (b.position_limits.max_industry_pct > b.position_limits.max_total_position_pct) {
    return `单行业上限 (${b.position_limits.max_industry_pct}%) 不能大于总仓位上限 (${b.position_limits.max_total_position_pct}%)`
  }
  if (draft.value.sell_rules.method === 'from_1y_low') {
    const ths = draft.value.sell_rules.from_1y_low.thresholds
    for (let i = 1; i < ths.length; i++) {
      const cur = ths[i]
      const prev = ths[i - 1]
      if (cur && prev && cur.rise_pct <= prev.rise_pct) {
        return 'from_1y_low 卖出档位的涨幅必须严格递增'
      }
    }
  }
  return ''
})

const marketHaltedPreview = computed(() => {
  const mpb = linkedGlobal.value.market_pb
  return mpb != null && mpb > draft.value.buy_rules.entry.market_pb_halt
})

const activeSellThresholds = computed(() =>
  draft.value.sell_rules.method === 'from_1y_low'
    ? draft.value.sell_rules.from_1y_low.thresholds
    : draft.value.sell_rules.from_buy_pb.thresholds
)

const firstSellRise = computed(() => {
  const ths = activeSellThresholds.value
  if (!ths.length) return 100
  return Math.min(...ths.map(t => Number(t.rise_pct || 100)))
})

const sellSimulation = computed(() => {
  let remain = 10000
  const method = draft.value.sell_rules.method
  if (method === 'from_1y_low') {
    return draft.value.sell_rules.from_1y_low.thresholds.map((t) => {
      const ratio = Math.min(Math.max(Number(t.sell_ratio || 0.5), 0.01), 1)
      const sold = Math.floor((remain * ratio) / 100) * 100 || remain
      remain = Math.max(remain - sold, 0)
      return {
        triggerLabel: `距低点 +${t.rise_pct}%`,
        soldShares: sold,
        sellPct: Math.round(ratio * 100),
        remainShares: remain,
        remainPct: (remain / 10000) * 100,
      }
    })
  }
  return [...draft.value.sell_rules.from_buy_pb.thresholds]
    .sort((a, b) => a.buy_pb_max - b.buy_pb_max)
    .map((t) => {
      const ratio = Math.min(Math.max(Number(t.sell_ratio || 0.5), 0.01), 1)
      const sold = Math.floor((10000 * ratio) / 100) * 100
      return {
        triggerLabel: `PB≤${t.buy_pb_max} · 涨+${t.rise_pct}%`,
        soldShares: sold,
        sellPct: Math.round(ratio * 100),
        remainShares: 10000 - sold,
        remainPct: ((10000 - sold) / 10000) * 100,
      }
    })
})

const buildBatchLadder = (dropPct: number) => {
  const step = Math.max(1, Number(dropPct || 10)) / 100
  const out = []
  let price = 10.0
  for (let i = 0; i < 4; i++) {
    out.push({ price, dropPct: Math.round((1 - price / 10.0) * 100) })
    price = price * (1 - step)
  }
  return out
}

const lowPbBatchPrices = computed(() => buildBatchLadder(draft.value.buy_rules.batch.low_pb_drop_pct))
const highPbBatchPrices = computed(() => buildBatchLadder(draft.value.buy_rules.batch.high_pb_drop_pct))

const fetchStrategies = async () => {
  try {
    const res = await strategyService.listStrategies()
    if (res.data.status === 'success') {
      strategies.value = res.data.data || []
      const firstStrategy = strategies.value[0]
      if (firstStrategy && !strategies.value.some(s => s.id === currentStrategyId.value)) {
        currentStrategyId.value = firstStrategy.id
      }
    }
  } catch (e) {
    ElMessage.error('获取策略列表失败')
  }
}

const fetchConfig = async () => {
  loading.value = true
  previewResult.value = null
  try {
    const res = await strategyService.getConfig(currentStrategyId.value)
    if (res.data.status === 'success') {
      const d = res.data.data
      strategy.value = d.strategy
      configHash.value = d.config_hash || ''
      hasBackup.value = Boolean(d.has_backup)
      configYaml.value = d.config_yaml || ''
      if (d.linked_global_params) linkedGlobal.value = d.linked_global_params
      const norm = normalizeConfig(d.config)
      original.value = JSON.parse(JSON.stringify(norm))
      draft.value = JSON.parse(JSON.stringify(norm))
    }
  } catch (e: any) {
    ElMessage.error('获取策略配置失败: ' + userMessage(e, '请稍后重试'))
  } finally {
    loading.value = false
  }
}

const switchStrategy = async (id: string) => {
  if (id === currentStrategyId.value) return
  if (hasChanges.value) {
    try {
      await ElMessageBox.confirm('当前有未保存修改，切换策略将放弃未保存更改，是否继续？', '提示', { type: 'warning' })
    } catch {
      return
    }
  }
  currentStrategyId.value = id
  await fetchConfig()
}

const resetDraft = () => {
  draft.value = JSON.parse(JSON.stringify(original.value))
  previewResult.value = null
}

const addLowThreshold = () => {
  const ths = draft.value.sell_rules.from_1y_low.thresholds
  const lastItem = ths[ths.length - 1]
  const lastRise = lastItem ? lastItem.rise_pct : 100
  ths.push({ rise_pct: lastRise + 100, sell_ratio: 0.5 })
}

const removeLowThreshold = (idx: number) => {
  if (draft.value.sell_rules.from_1y_low.thresholds.length <= 1) return
  draft.value.sell_rules.from_1y_low.thresholds.splice(idx, 1)
}

const addPbThreshold = () => {
  const ths = draft.value.sell_rules.from_buy_pb.thresholds
  const maxPb = ths.length ? Math.max(...ths.map(t => t.buy_pb_max)) : 1.5
  ths.push({ buy_pb_max: Number((maxPb + 0.5).toFixed(2)), rise_pct: 50, sell_ratio: 0.5 })
}

const removePbThreshold = (idx: number) => {
  if (draft.value.sell_rules.from_buy_pb.thresholds.length <= 1) return
  draft.value.sell_rules.from_buy_pb.thresholds.splice(idx, 1)
}

const saveStructuredConfig = async () => {
  if (validationError.value) {
    ElMessage.warning(validationError.value)
    return
  }
  saving.value = true
  try {
    const res = await strategyService.updateConfig(currentStrategyId.value, {
      config: draft.value,
      expected_hash: configHash.value || undefined,
    })
    if (res.data.status === 'success') {
      ElMessage.success(res.data.message || '策略配置已保存')
      await fetchConfig()
    }
  } catch (e: any) {
    ElMessage.error('保存失败: ' + userMessage(e, '请检查参数'))
  } finally {
    saving.value = false
  }
}

const openYamlDrawer = () => {
  rawYamlDraft.value = configYaml.value
  yamlDrawerVisible.value = true
}

const saveRawYaml = async () => {
  saving.value = true
  try {
    const res = await strategyService.updateConfig(currentStrategyId.value, {
      config_yaml: rawYamlDraft.value,
      expected_hash: configHash.value || undefined,
    })
    if (res.data.status === 'success') {
      ElMessage.success('YAML 已校验并保存')
      yamlDrawerVisible.value = false
      await fetchConfig()
    }
  } catch (e: any) {
    ElMessage.error('保存失败: ' + userMessage(e, 'YAML 校验未通过'))
  } finally {
    saving.value = false
  }
}

const runDryPreview = async () => {
  if (validationError.value) {
    ElMessage.warning(validationError.value)
    return
  }
  previewLoading.value = true
  try {
    const res = await strategyService.previewConfig(
      currentStrategyId.value,
      draft.value,
      currentAccountId.value || undefined,
    )
    if (res.data.status === 'success') {
      previewResult.value = res.data.data
      ElMessage.success('影响试算完成（未写入数据库）')
    }
  } catch (e: any) {
    ElMessage.error('试算失败: ' + userMessage(e, '请稍后重试'))
  } finally {
    previewLoading.value = false
  }
}

const rollbackConfig = async (mode: 'backup' | 'default') => {
  const text = mode === 'backup'
    ? '确定从上次保存的 .bak 备份恢复配置吗？'
    : '确定将当前策略参数重置为《大数投资》默认模板吗？'
  try {
    await ElMessageBox.confirm(text, '确认操作', { type: 'warning' })
  } catch {
    return
  }
  loading.value = true
  try {
    const res = await strategyService.rollbackConfig(
      currentStrategyId.value,
      mode,
      configHash.value || undefined,
    )
    if (res.data.status === 'success') {
      ElMessage.success(res.data.message || '已恢复')
      await fetchConfig()
    }
  } catch (e: any) {
    ElMessage.error('操作失败: ' + userMessage(e, '请稍后重试'))
  } finally {
    loading.value = false
  }
}

const openCloneDialog = () => {
  cloneForm.value = {
    new_id: `${currentStrategyId.value}_copy`,
    name: `${strategy.value?.name || '策略'} 副本`,
    description: strategy.value?.description || '',
  }
  cloneDialogVisible.value = true
}

const submitClone = async () => {
  if (!cloneForm.value.new_id.trim() || !cloneForm.value.name.trim()) {
    ElMessage.warning('请填写策略 ID 与名称')
    return
  }
  cloning.value = true
  try {
    const res = await strategyService.cloneStrategy({
      source_id: currentStrategyId.value,
      new_id: cloneForm.value.new_id.trim(),
      name: cloneForm.value.name.trim(),
      description: cloneForm.value.description,
    })
    if (res.data.status === 'success') {
      ElMessage.success(res.data.message || '策略已创建')
      cloneDialogVisible.value = false
      await fetchStrategies()
      currentStrategyId.value = res.data.data.id
      await fetchConfig()
    }
  } catch (e: any) {
    ElMessage.error('创建失败: ' + userMessage(e, '请检查 ID 格式'))
  } finally {
    cloning.value = false
  }
}

const toggleStatus = async () => {
  if (!strategy.value) return
  const nextStatus = strategy.value.status === 'active' ? 'paused' : 'active'
  try {
    const res = await strategyService.updateStrategyMeta(strategy.value.id, { status: nextStatus })
    if (res.data.status === 'success') {
      strategy.value = res.data.data
      const idx = strategies.value.findIndex(s => s.id === strategy.value?.id)
      if (idx >= 0) strategies.value[idx] = res.data.data
      ElMessage.success(nextStatus === 'active' ? '策略已启用' : '策略已暂停')
    }
  } catch (e: any) {
    ElMessage.error('更新状态失败: ' + userMessage(e, ''))
  }
}

const confirmDeleteStrategy = async () => {
  if (!strategy.value || strategy.value.id === 'dashu_v1') return
  try {
    await ElMessageBox.confirm(`确定永久删除策略「${strategy.value.name}」及其配置文件吗？`, '删除策略', { type: 'warning' })
  } catch {
    return
  }
  try {
    await strategyService.deleteStrategy(strategy.value.id)
    ElMessage.success('策略已删除')
    currentStrategyId.value = 'dashu_v1'
    await fetchStrategies()
    await fetchConfig()
  } catch (e: any) {
    ElMessage.error('删除失败: ' + userMessage(e, ''))
  }
}

const goBacktestWithStrategy = () => {
  router.push({ path: '/backtest', query: { strategy: currentStrategyId.value } })
}

onMounted(async () => {
  await fetchStrategies()
  await fetchConfig()
})

onActivated(async () => {
  if (!hasChanges.value) {
    await fetchStrategies()
  }
})
</script>

<style scoped>
.sc-page {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding-bottom: 24px;
}

.sc-intro-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}

.sc-intro-left,
.sc-intro-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.sc-dot {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  margin-right: 6px;
}
.dot-active { background: var(--success-color); }
.dot-paused { background: var(--text-muted); }

.sc-link-btn {
  border: 1px solid var(--border-color);
  background: var(--card-bg);
  color: var(--primary-color);
  font-size: 12px;
  font-weight: 500;
  padding: 5px 11px;
  border-radius: 8px;
  cursor: pointer;
  transition: all 0.15s ease;
}
.sc-link-btn:hover {
  border-color: var(--primary-color);
  background: rgba(10, 132, 255, 0.08);
}

.sc-dirty-bar {
  position: sticky;
  top: 0;
  z-index: 15;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 16px;
  border-radius: 10px;
  background: rgba(245, 158, 11, 0.12);
  border: 1px solid rgba(245, 158, 11, 0.35);
  backdrop-filter: blur(12px);
}
.sc-dirty-left {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--text-color);
}
.sc-dirty-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: #f59e0b;
}
.sc-dirty-actions {
  display: flex;
  gap: 8px;
}

/* ── 3-col KPI cards (matching StrategyParamsWorkspace) ── */
.sc-grid-3 {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}

.dcs-kpi-card {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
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
  font-weight: 600;
  color: var(--text-secondary);
}

.dcs-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
}
.pill-ok { background: rgba(48, 209, 88, 0.14); color: var(--success-color); }
.pill-danger { background: rgba(255, 69, 58, 0.14); color: var(--danger-color); }
.pill-info { background: rgba(10, 132, 255, 0.14); color: var(--primary-color); }
.pill-warn { background: rgba(245, 158, 11, 0.15); color: #f59e0b; }
.pill-neutral { background: rgba(128, 128, 128, 0.14); color: var(--text-secondary); }

.dcs-kpi-primary {
  font-size: 20px;
  font-weight: 700;
  color: var(--text-color);
  line-height: 1.25;
}
.dcs-kpi-primary small {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
  margin-left: 6px;
}
.dcs-kpi-meta {
  font-size: 12px;
  color: var(--text-secondary);
}
.dcs-kpi-foot {
  margin: 0;
  font-size: 11.5px;
  color: var(--text-muted);
  line-height: 1.45;
}

.inline-link {
  border: none;
  background: transparent;
  color: var(--primary-color);
  cursor: pointer;
  padding: 0;
  font-size: 11.5px;
}
.inline-link:hover { text-decoration: underline; }

/* ── Main workspace ── */
.sc-workspace {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 340px;
  gap: 14px;
  align-items: start;
}

.sc-left,
.sc-right {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.sc-panel,
.sc-sim-card {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  padding: 16px;
}

.sc-panel-head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding-bottom: 12px;
  margin-bottom: 14px;
  border-bottom: 1px solid var(--border-color);
}

.sc-panel-title {
  margin: 0;
  font-size: 14px;
  font-weight: 600;
  color: var(--text-color);
}

.sc-panel-sub {
  margin: 3px 0 0;
  font-size: 12px;
  color: var(--text-secondary);
}

.sc-form-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
}

.sc-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.sc-field label {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-color);
}
.sc-hint {
  font-size: 11px;
  color: var(--text-muted);
}

.sc-inline-error {
  margin-top: 12px;
  padding: 8px 12px;
  border-radius: 8px;
  background: rgba(255, 69, 58, 0.12);
  color: var(--danger-color);
  font-size: 12px;
  font-weight: 500;
}

.sc-switches {
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px solid var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.sc-switch-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  padding: 10px 12px;
  border-radius: 9px;
  background: rgba(128, 128, 128, 0.05);
}

.sc-sw-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-color);
}
.sc-sw-desc {
  font-size: 11.5px;
  color: var(--text-secondary);
  margin-top: 2px;
}
.sc-sw-ctrl {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.sc-sw-unit {
  font-size: 12px;
  color: var(--text-secondary);
}

/* ── Right simulation cards ── */
.sc-sim-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  margin-bottom: 12px;
}
.sc-sim-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-color);
}
.sc-sim-sub {
  font-size: 11px;
  color: var(--text-muted);
}

.sc-ladder {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.sc-ladder-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.sc-ladder-top {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
}
.sc-ladder-label { color: var(--text-color); font-weight: 600; }
.sc-ladder-sell { color: var(--success-color); }
.sc-ladder-bar {
  height: 6px;
  border-radius: 99px;
  background: rgba(128, 128, 128, 0.16);
  overflow: hidden;
}
.sc-ladder-fill {
  height: 100%;
  border-radius: 99px;
  background: var(--primary-color);
  transition: width 0.25s ease;
}
.sc-ladder-foot {
  font-size: 11px;
  color: var(--text-secondary);
}

.sc-batch-compare {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}
.sc-batch-col {
  padding: 10px;
  border-radius: 8px;
  background: rgba(128, 128, 128, 0.05);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.sc-batch-col-title {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-secondary);
  margin-bottom: 2px;
}
.sc-batch-row {
  display: flex;
  justify-content: space-between;
  font-size: 12px;
  color: var(--text-color);
}
.sc-batch-row .muted { color: var(--text-muted); }

.sc-preview-grid {
  display: grid;
  grid-template-columns: repeat(2, 1fr);
  gap: 8px;
  margin-bottom: 10px;
}
.sc-pv-box {
  padding: 8px 10px;
  border-radius: 8px;
  background: rgba(128, 128, 128, 0.06);
}
.sc-pv-label {
  font-size: 11px;
  color: var(--text-secondary);
}
.sc-pv-val {
  font-size: 13px;
  margin-top: 2px;
}
.text-buy { color: var(--danger-color); }
.text-sell { color: var(--success-color); }

.sc-diff-list {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 11.5px;
}
.sc-diff-row {
  padding: 5px 8px;
  border-radius: 6px;
}
.sc-diff-row.is-add { background: rgba(255, 69, 58, 0.08); color: var(--danger-color); }
.sc-diff-row.is-rm { background: rgba(128, 128, 128, 0.10); color: var(--text-secondary); }
.sc-diff-empty {
  font-size: 12px;
  color: var(--text-muted);
  text-align: center;
  padding: 6px 0;
}

.sc-save-footer {
  display: flex;
  gap: 8px;
}

.mono {
  font-family: 'SF Mono', 'Menlo', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

.yaml-editor :deep(.el-textarea__inner) {
  font-family: 'SF Mono', 'Menlo', ui-monospace, monospace;
  font-size: 12px;
  line-height: 1.6;
}

@media (max-width: 1120px) {
  .sc-grid-3 { grid-template-columns: 1fr; }
  .sc-workspace { grid-template-columns: 1fr; }
  .sc-form-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
