<template>
  <div class="iv-page" v-loading="loading">
    <!-- ── 顶栏中间插槽：层级 / 指标 / 统计窗口分段器 ── -->
    <Teleport to="#header-center-slot" v-if="headerCenterReady">
      <div class="iv-header-controls">
        <div class="ui-seg" role="tablist" aria-label="行业层级">
          <button
            type="button"
            :class="['ui-seg-btn', { active: level === 'l2' }]"
            @click="level = 'l2'"
          >
            二级行业
          </button>
          <button
            type="button"
            :class="['ui-seg-btn', { active: level === 'l1' }]"
            @click="level = 'l1'"
          >
            一级行业
          </button>
        </div>

        <div class="ui-seg" role="tablist" aria-label="估值指标">
          <button
            type="button"
            :class="['ui-seg-btn', { active: metric === 'pb' }]"
            @click="metric = 'pb'"
          >
            PB
          </button>
          <button
            type="button"
            :class="['ui-seg-btn', { active: metric === 'pe' }]"
            @click="metric = 'pe'"
          >
            PE(TTM)
          </button>
        </div>

        <div class="ui-seg" role="tablist" aria-label="历史窗口">
          <button
            v-for="w in windows"
            :key="w"
            type="button"
            :class="['ui-seg-btn', { active: windowYears === w }]"
            @click="windowYears = w"
          >
            近{{ w }}年
          </button>
        </div>
      </div>
    </Teleport>

    <!-- ── 顶栏右侧插槽：刷新统计 ── -->
    <Teleport to="#header-right-slot" v-if="headerRightReady">
      <div class="action-bar">
        <span v-if="asofDate" class="iv-asof-chip mono">截至 {{ asofDate }}</span>
        <button
          type="button"
          class="action-btn action-btn--primary"
          :disabled="refreshing"
          @click="handleRefresh"
        >
          {{ refreshing ? '重算中…' : '刷新统计' }}
        </button>
      </div>
    </Teleport>

    <!-- 兜底工具栏（非 App.vue 挂载时） -->
    <div v-if="!headerCenterReady" class="iv-fallback-bar">
      <div class="iv-header-controls">
        <div class="ui-seg">
          <button type="button" :class="['ui-seg-btn', { active: level === 'l2' }]" @click="level = 'l2'">二级行业</button>
          <button type="button" :class="['ui-seg-btn', { active: level === 'l1' }]" @click="level = 'l1'">一级行业</button>
        </div>
        <div class="ui-seg">
          <button type="button" :class="['ui-seg-btn', { active: metric === 'pb' }]" @click="metric = 'pb'">PB</button>
          <button type="button" :class="['ui-seg-btn', { active: metric === 'pe' }]" @click="metric = 'pe'">PE(TTM)</button>
        </div>
        <div class="ui-seg">
          <button v-for="w in windows" :key="w" type="button" :class="['ui-seg-btn', { active: windowYears === w }]" @click="windowYears = w">近{{ w }}年</button>
        </div>
      </div>
      <button type="button" class="action-btn action-btn--primary" :disabled="refreshing" @click="handleRefresh">
        {{ refreshing ? '重算中…' : '刷新统计' }}
      </button>
    </div>

    <!-- ── 正式估值新鲜度 / 缺失提示 ── -->
    <el-alert
      v-if="asofStale || asofMissing || partialFactorMissing"
      type="warning"
      show-icon
      :closable="false"
      style="margin-bottom: 12px"
      :title="freshnessBannerTitle"
    />

    <!-- ── 顶部 3 列 KPI 概览卡 ── -->
    <div class="dcs-grid-3">
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">低估机会行业（≤ P20）</span>
          <span class="dcs-pill pill-neg">历史分位 ≤ 20%</span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ zoneCounts.low }} <small>/ {{ items.length }} 个{{ level === 'l2' ? '二级' : '一级' }}行业</small>
        </div>
        <p class="dcs-kpi-foot">
          代表：{{ lowestNames || '暂无' }}
        </p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">合理估值区间（P20 ~ P80）</span>
          <span class="dcs-pill pill-info">中枢附近</span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ zoneCounts.mid }} <small>占比 {{ items.length ? ((zoneCounts.mid / items.length) * 100).toFixed(0) : 0 }}%</small>
        </div>
        <p class="dcs-kpi-foot">
          统计口径：行业内正估值个股每日截面中位数（近 {{ windowYears }} 年 {{ metricLabel }}）
        </p>
      </article>

      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">偏高警戒行业（≥ P80）</span>
          <span class="dcs-pill pill-pos">历史分位 ≥ 80%</span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ zoneCounts.high }} <small>/ {{ items.length }} 个行业</small>
        </div>
        <p class="dcs-kpi-foot">
          代表：{{ highestNames || '暂无' }}
        </p>
      </article>
    </div>

    <!-- ── P0 / P10 / P20 / P50 / P80 分位含义直白图解卡片 ── -->
    <section class="iv-guide-bar">
      <div class="iv-guide-item">
        <span class="iv-guide-badge badge-p0">P0 · 区间历史最低</span>
        <span class="iv-guide-desc">
          过去 {{ windowYears }} 年曾到过的<strong>历史最低估值</strong>；对应满仓安全边际底线，<strong>大数锚点首选参考 min(P0, {{ metric === 'pb' ? '1.0' : '10' }})</strong>。
        </span>
      </div>
      <div class="iv-guide-item">
        <span class="iv-guide-badge badge-extreme">P10 · 极低底部区</span>
        <span class="iv-guide-desc">
          过去 {{ windowYears }} 年仅有 <strong>10%</strong> 交易日更低，代表熊市底部区间，可作为次严苛底线对照。
        </span>
      </div>
      <div class="iv-guide-item">
        <span class="iv-guide-badge badge-low">P20 · 低估关注线</span>
        <span class="iv-guide-desc">
          过去 {{ windowYears }} 年有 <strong>20%</strong> 交易日更低，属于历史便宜区入口，适合开始关注或左侧分批建仓。
        </span>
      </div>
      <div class="iv-guide-item">
        <span class="iv-guide-badge badge-mid">P50 · 历史中位数</span>
        <span class="iv-guide-desc">
          过去 {{ windowYears }} 年一半时间高于它、一半低于它，代表行业<strong>长期估值中枢（正常价）</strong>。
        </span>
      </div>
      <div class="iv-guide-item">
        <span class="iv-guide-badge badge-high">P80 · 高估警戒线</span>
        <span class="iv-guide-desc">
          过去 {{ windowYears }} 年 <strong>80%</strong> 交易日都比它便宜，进入此区间说明已处历史高位，需警惕追高。
        </span>
      </div>
    </section>

    <!-- ── 空状态（首次未计算时引导一键计算） ── -->
    <section v-if="!loading && items.length === 0" class="dcs-panel iv-empty-panel">
      <p class="iv-empty-title">尚未生成行业历史估值缓存</p>
      <p class="iv-empty-sub">点击下方按钮从本地行情库（2015 年至今）统计全部 30 个一级与 128 个二级行业的 PB / PE_TTM 中位数与分位，约需 15 秒。</p>
      <button type="button" class="action-btn action-btn--primary" :disabled="refreshing" @click="handleRefresh">
        {{ refreshing ? '正在计算近 10 年行业估值…' : '立即生成行业估值统计' }}
      </button>
    </section>

    <!-- ── 行业估值统计总表 ── -->
    <section v-else class="dcs-panel">
      <div class="dcs-panel-head">
        <div class="iv-head-left">
          <span class="dcs-panel-title">
            {{ level === 'l2' ? '二级行业' : '一级行业' }} {{ metricLabel }} 中位数与历史分位（近 {{ windowYears }} 年）
          </span>
          <span class="dcs-panel-sub">共 {{ filteredItems.length }} 个行业 · 点击任意行查看历史走势曲线</span>
        </div>

        <div class="iv-table-filters">
          <div class="ui-seg ui-seg--sm">
            <button type="button" :class="['ui-seg-btn', { active: zoneFilter === 'all' }]" @click="zoneFilter = 'all'">全部</button>
            <button type="button" :class="['ui-seg-btn', { active: zoneFilter === 'extreme' }]" @click="zoneFilter = 'extreme'">极低 ≤10%</button>
            <button type="button" :class="['ui-seg-btn', { active: zoneFilter === 'low' }]" @click="zoneFilter = 'low'">低估 ≤20%</button>
            <button type="button" :class="['ui-seg-btn', { active: zoneFilter === 'mid' }]" @click="zoneFilter = 'mid'">合理</button>
            <button type="button" :class="['ui-seg-btn', { active: zoneFilter === 'high' }]" @click="zoneFilter = 'high'">高估 ≥80%</button>
          </div>
          <el-select
            v-if="level === 'l2'"
            v-model="selectedL1"
            clearable
            placeholder="筛选一级行业"
            size="small"
            style="width: 140px"
          >
            <el-option v-for="l1 in l1Options" :key="l1" :label="l1" :value="l1" />
          </el-select>
          <el-input
            v-model="searchText"
            placeholder="搜索行业名称..."
            clearable
            size="small"
            style="width: 180px"
          />
        </div>
      </div>

      <div class="ui-table-wrap iv-table-wrap">
        <table class="ui-table iv-table">
          <thead>
            <tr>
              <th
                class="sortable"
                :class="sortClass('industry')"
                style="width: 16%"
                title="点击按行业名称排序（升序 → 降序 → 恢复默认）"
                @click="toggleSort('industry')"
              >
                行业名称<span v-if="sortIcon('industry')" class="ui-sort-arrow">{{ sortIcon('industry') }}</span>
              </th>
              <th
                class="num-col sortable"
                :class="sortClass('stock_count')"
                style="width: 5%"
                title="点击按样本股数排序（升序 → 降序 → 恢复默认）"
                @click="toggleSort('stock_count')"
              >
                样本<span v-if="sortIcon('stock_count')" class="ui-sort-arrow">{{ sortIcon('stock_count') }}</span>
              </th>
              <th
                class="num-col sortable"
                :class="sortClass('current')"
                style="width: 8%"
                title="点击排序（升序 → 降序 → 恢复默认）"
                @click="toggleSort('current')"
              >
                当前 {{ metricLabel }}<span v-if="sortIcon('current')" class="ui-sort-arrow">{{ sortIcon('current') }}</span>
              </th>
              <th
                class="sortable"
                :class="sortClass('pct')"
                style="width: 14%"
                title="点击排序（升序 → 降序 → 恢复默认）"
                @click="toggleSort('pct')"
              >
                近{{ windowYears }}年分位<span v-if="sortIcon('pct')" class="ui-sort-arrow">{{ sortIcon('pct') }}</span>
              </th>
              <th
                class="num-col sortable"
                :class="sortClass('p0')"
                style="width: 8.5%"
                title="选定时间段内曾经到过的历史最低估值（点击：升序 → 降序 → 恢复默认）"
                @click="toggleSort('p0')"
              >
                P0 最低<span v-if="sortIcon('p0')" class="ui-sort-arrow">{{ sortIcon('p0') }}</span>
              </th>
              <th
                class="num-col sortable"
                :class="sortClass('p10')"
                style="width: 8.5%"
                title="过去窗口期内仅有 10% 的交易日低于此值（点击：升序 → 降序 → 恢复默认）"
                @click="toggleSort('p10')"
              >
                P10 极低<span v-if="sortIcon('p10')" class="ui-sort-arrow">{{ sortIcon('p10') }}</span>
              </th>
              <th
                class="num-col sortable"
                :class="sortClass('p20')"
                style="width: 8.5%"
                title="过去窗口期内仅有 20% 的交易日低于此值（点击：升序 → 降序 → 恢复默认）"
                @click="toggleSort('p20')"
              >
                P20 低估<span v-if="sortIcon('p20')" class="ui-sort-arrow">{{ sortIcon('p20') }}</span>
              </th>
              <th
                class="num-col sortable"
                :class="sortClass('p50')"
                style="width: 8.5%"
                title="过去窗口期内的历史中位数（点击：升序 → 降序 → 恢复默认）"
                @click="toggleSort('p50')"
              >
                P50 中位<span v-if="sortIcon('p50')" class="ui-sort-arrow">{{ sortIcon('p50') }}</span>
              </th>
              <th
                class="num-col sortable"
                :class="sortClass('p80')"
                style="width: 8.5%"
                title="过去窗口期内有 80% 的交易日低于此值（点击：升序 → 降序 → 恢复默认）"
                @click="toggleSort('p80')"
              >
                P80 高估<span v-if="sortIcon('p80')" class="ui-sort-arrow">{{ sortIcon('p80') }}</span>
              </th>
              <th
                v-if="level === 'l2'"
                class="num-col sortable"
                :class="sortClass('anchor')"
                style="width: 9.5%"
                title="点击按系统锚点排序（升序 → 降序 → 恢复默认）"
                @click="toggleSort('anchor')"
              >
                系统锚点<span v-if="sortIcon('anchor')" class="ui-sort-arrow">{{ sortIcon('anchor') }}</span>
              </th>
              <th style="width: 5%">操作</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in filteredItems"
              :key="row.industry"
              :class="['iv-row', { 'is-active': activeIndustry === row.industry }]"
              @click="openHistory(row)"
            >
              <td>
                <div class="iv-ind-cell">
                  <span class="iv-ind-name">{{ row.industry }}</span>
                  <span v-if="level === 'l2' && row.parent_l1" class="iv-l1-tag">{{ row.parent_l1 }}</span>
                </div>
              </td>
              <td class="num-col mono muted">{{ row.stock_count }}</td>
              <td class="num-col mono strong">{{ fmtVal(getMetricVal(row, 'current')) }}</td>
              <td>
                <div class="iv-pct-cell">
                  <div class="iv-pct-track">
                    <div
                      :class="['iv-pct-fill', pctColorClass(getMetricVal(row, 'pct'))]"
                      :style="{ width: `${Math.min(100, Math.max(0, getMetricVal(row, 'pct') ?? 0))}%` }"
                    />
                  </div>
                  <span :class="['iv-pct-text mono', pctTextClass(getMetricVal(row, 'pct'))]">
                    {{ fmtPct(getMetricVal(row, 'pct')) }}
                  </span>
                </div>
              </td>
              <td class="num-col mono val-p0">{{ fmtVal(getMetricVal(row, 'p0')) }}</td>
              <td class="num-col mono val-extreme">{{ fmtVal(getMetricVal(row, 'p10')) }}</td>
              <td class="num-col mono val-low">{{ fmtVal(getMetricVal(row, 'p20')) }}</td>
              <td class="num-col mono">{{ fmtVal(getMetricVal(row, 'p50')) }}</td>
              <td class="num-col mono val-high">{{ fmtVal(getMetricVal(row, 'p80')) }}</td>
              <td v-if="level === 'l2'" class="num-col mono">
                <span :class="anchorSource(row) === 'explicit' ? 'anchor-explicit' : 'muted'">
                  {{ fmtVal(getMetricVal(row, 'anchor')) }}
                </span>
                <span v-if="anchorSource(row) === 'default'" class="anchor-def-tag">默认</span>
                <span v-else-if="anchorSource(row) === 'fallback'" class="anchor-def-tag">{{ anchorMatchedKey(row) || '继承' }}</span>
              </td>
              <td @click.stop>
                <button type="button" class="iv-link-btn" @click="openHistory(row)">走势</button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- ── 行业历史走势与锚点参考弹窗 ── -->
    <el-dialog
      v-model="historyVisible"
      :title="historyDialogTitle"
      width="860px"
      destroy-on-close
      class="iv-history-dialog"
    >
      <div v-loading="historyLoading" class="iv-dialog-body">
        <el-alert
          v-if="historyLoadError"
          type="error"
          show-icon
          :closable="false"
          style="margin-bottom: 12px"
          :title="`加载「${activeIndustry || '行业'}」历史估值走势失败：${historyLoadError}`"
        />
        <el-alert
          v-else-if="historyData?.asof_stale || historyData?.asof_missing || historyPartialFactorMissing"
          type="warning"
          show-icon
          :closable="false"
          style="margin-bottom: 12px"
          :title="historyFreshnessTitle"
        />

        <div v-if="historyData?.summary && !historyLoadError" class="iv-summary-strip">
          <div class="iv-ss-item">
            <span class="iv-ss-label">当前 {{ metricLabel }}</span>
            <strong class="iv-ss-val mono">{{ fmtVal(historyData.asof_stale ? null : (metric === 'pb' ? historyData.summary.pb_current : historyData.summary.pe_current)) }}</strong>
          </div>
          <div class="iv-ss-item">
            <span class="iv-ss-label">历史分位</span>
            <strong :class="['iv-ss-val mono', historyData.asof_stale ? '' : pctTextClass(metric === 'pb' ? historyData.summary.pb_pct : historyData.summary.pe_pct)]">
              {{ fmtPct(historyData.asof_stale ? null : (metric === 'pb' ? historyData.summary.pb_pct : historyData.summary.pe_pct)) }}
            </strong>
          </div>
          <div class="iv-ss-item">
            <span class="iv-ss-label">P0 区间最低</span>
            <strong class="iv-ss-val mono val-p0">{{ fmtVal(historyData.asof_stale ? null : (metric === 'pb' ? historyData.summary.pb_p0 : historyData.summary.pe_p0)) }}</strong>
          </div>
          <div class="iv-ss-item">
            <span class="iv-ss-label">P10 极低区</span>
            <strong class="iv-ss-val mono val-extreme">{{ fmtVal(historyData.asof_stale ? null : (metric === 'pb' ? historyData.summary.pb_p10 : historyData.summary.pe_p10)) }}</strong>
          </div>
          <div class="iv-ss-item">
            <span class="iv-ss-label">P20 低估线</span>
            <strong class="iv-ss-val mono val-low">{{ fmtVal(historyData.asof_stale ? null : (metric === 'pb' ? historyData.summary.pb_p20 : historyData.summary.pe_p20)) }}</strong>
          </div>
          <div class="iv-ss-item">
            <span class="iv-ss-label">P50 中位数</span>
            <strong class="iv-ss-val mono">{{ fmtVal(historyData.asof_stale ? null : (metric === 'pb' ? historyData.summary.pb_p50 : historyData.summary.pe_p50)) }}</strong>
          </div>
          <div class="iv-ss-item">
            <span class="iv-ss-label">P80 高估线</span>
            <strong class="iv-ss-val mono val-high">{{ fmtVal(historyData.asof_stale ? null : (metric === 'pb' ? historyData.summary.pb_p80 : historyData.summary.pe_p80)) }}</strong>
          </div>
          <div v-if="level === 'l2'" class="iv-ss-item">
            <span class="iv-ss-label">当前系统锚点</span>
            <strong class="iv-ss-val mono anchor-explicit">{{ fmtVal(metric === 'pb' ? historyData.summary.pb_anchor : historyData.summary.pe_anchor) }}</strong>
          </div>
        </div>

        <div v-show="!historyLoadError && !historyData?.asof_stale" ref="chartEl" class="iv-chart-box" />

        <!-- 二级行业提供手动参考写入锚点（绝不自动覆盖，必须人工确认） -->
        <div v-if="level === 'l2' && historyData?.summary && !historyData.asof_stale && !historyLoadError" class="iv-apply-bar">
          <div class="iv-apply-left">
            <span class="iv-apply-label">参考设定「{{ historyData.anchor_key }}」的 {{ metricLabel }} 锚点：</span>
            <button
              v-if="dashuSuggestedAnchor !== null"
              type="button"
              class="iv-chip-btn iv-chip-btn--accent"
              :title="`按大数投资满仓安全边际：min(P0, ${metric === 'pb' ? '1.0' : '10'})，只向下压不突破绝对底线`"
              @click="anchorDraft = dashuSuggestedAnchor"
            >
              大数建议 min(P0,{{ metric === 'pb' ? '1.0' : '10' }}) = {{ fmtVal(dashuSuggestedAnchor) }}
            </button>
            <button
              v-if="refP0 !== null"
              type="button"
              class="iv-chip-btn"
              @click="anchorDraft = Number(refP0.toFixed(metric === 'pb' ? 2 : 1))"
            >
              P0 ({{ fmtVal(refP0) }})
            </button>
            <button
              v-if="refP10 !== null"
              type="button"
              class="iv-chip-btn"
              @click="anchorDraft = Number(refP10.toFixed(metric === 'pb' ? 2 : 1))"
            >
              P10 ({{ fmtVal(refP10) }})
            </button>
            <button
              v-if="refP20 !== null"
              type="button"
              class="iv-chip-btn"
              @click="anchorDraft = Number(refP20.toFixed(metric === 'pb' ? 2 : 1))"
            >
              P20 ({{ fmtVal(refP20) }})
            </button>
          </div>
          <div class="iv-apply-right">
            <input
              v-model.number="anchorDraft"
              type="number"
              :step="metric === 'pb' ? '0.05' : '0.5'"
              min="0.01"
              class="iv-draft-input mono"
            />
            <button
              type="button"
              class="action-btn action-btn--primary"
              :disabled="applyingAnchor || historyLoading || !historyMatchesCurrent || !anchorDraft || anchorDraft <= 0"
              @click="handleApplyAnchor"
            >
              {{ applyingAnchor ? '写入中…' : '更新为系统锚点' }}
            </button>
          </div>
        </div>
        <div v-else-if="level === 'l2' && historyData?.asof_stale && !historyLoadError" class="iv-apply-bar iv-apply-bar--disabled">
          <span class="iv-apply-label">历史估值缓存已过期，P0 / P10 / P20 分位建议与系统锚点写入已禁用，请先点击主页面「刷新统计」。</span>
        </div>
      </div>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted, onBeforeUnmount, onActivated, onDeactivated, nextTick } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import * as echarts from 'echarts'
import { userMessage } from '../api'
import {
  useTriStateSort,
  compareNullableNumber,
  compareNullableText,
} from '../composables/useTriStateSort'
import {
  industryValuationService,
  type IndustryValuationHistoryResponse,
  type IndustryValuationItem,
  type ValuationLevel,
  type ValuationMetric,
  type ValuationWindow,
} from '../services/industryValuation'

defineOptions({ name: 'IndustryValuation' })

const windows: ValuationWindow[] = [3, 5, 10, 15, 20]
const level = ref<ValuationLevel>('l2')
const metric = ref<ValuationMetric>('pb')
const windowYears = ref<ValuationWindow>(5)

const headerCenterReady = ref(false)
const headerRightReady = ref(false)
const loading = ref(false)
const refreshing = ref(false)
const asofDate = ref('')
const expectedAsofDate = ref<string | null>(null)
const asofStale = ref(false)
const asofMissing = ref(false)
const staleReason = ref<string | null>(null)
const availableFactors = ref<string[]>([])
const scoringConfigHash = ref('')
const items = ref<IndustryValuationItem[]>([])

const partialFactorMissing = computed(
  () =>
    !asofStale.value &&
    items.value.length > 0 &&
    availableFactors.value.length > 0 &&
    availableFactors.value.length < 2,
)

const freshnessBannerTitle = computed(() => {
  if (asofStale.value) {
    const exp = expectedAsofDate.value ? `（应为 ${expectedAsofDate.value}）` : ''
    const reason = staleReason.value ? ` [${staleReason.value}]` : ''
    return `行业估值缓存已过期${exp}${reason}，当前值已隐藏，请点击右上角「刷新统计」重新计算。`
  }
  if (asofMissing.value || partialFactorMissing.value) {
    const hasPb = availableFactors.value.includes('pb')
    const hasPe = availableFactors.value.includes('pe') || availableFactors.value.includes('pe_ttm')
    const missingFactors: string[] = []
    if (!hasPb) missingFactors.push('PB')
    if (!hasPe) missingFactors.push('PE(TTM)')
    const avail = availableFactors.value.length
      ? `当前可用因子：${availableFactors.value.join(' / ').toUpperCase()}`
      : '当前暂无可用估值因子'
    const miss = missingFactors.length ? `缺少 ${missingFactors.join(' / ')} 截面数据；` : ''
    return `当前截至日估值截面数据不完整（${miss}${avail}）。`
  }
  return ''
})

const zoneFilter = ref<'all' | 'extreme' | 'low' | 'mid' | 'high'>('all')
const selectedL1 = ref('')
const searchText = ref('')

type ValuationSortKey =
  | 'industry'
  | 'stock_count'
  | 'current'
  | 'pct'
  | 'p0'
  | 'p10'
  | 'p20'
  | 'p50'
  | 'p80'
  | 'anchor'

const {
  sortKey,
  sortOrder,
  toggleSort,
  resetSort,
  sortIcon,
  sortClass,
} = useTriStateSort<ValuationSortKey>(null, null)

// 历史弹窗
const activeIndustry = ref('')
const historyVisible = ref(false)
const historyLoading = ref(false)
const historyLoadError = ref('')
const historyData = ref<IndustryValuationHistoryResponse | null>(null)
const historySnapshotHash = ref('')
const historySnapshotAnchorKey = ref('')
const historySnapshotMetric = ref<ValuationMetric>('pb')
const chartEl = ref<HTMLDivElement | null>(null)
let chartInstance: echarts.ECharts | null = null
const anchorDraft = ref<number>(1.0)
const applyingAnchor = ref(false)

const metricLabel = computed(() => (metric.value === 'pb' ? 'PB' : 'PE(TTM)'))

const getMetricVal = (
  row: IndustryValuationItem,
  field: 'current' | 'p0' | 'p10' | 'p20' | 'p50' | 'p80' | 'pct' | 'anchor',
): number | null => {
  const prefix = metric.value === 'pb' ? 'pb' : 'pe'
  return (row as any)[`${prefix}_${field}`] ?? null
}

const anchorSource = (row: IndustryValuationItem) =>
  metric.value === 'pb' ? row.pb_anchor_source : row.pe_anchor_source

const anchorMatchedKey = (row: IndustryValuationItem) =>
  metric.value === 'pb' ? row.pb_anchor_key : row.pe_anchor_key

const fmtVal = (val: number | null | undefined) => {
  if (val === null || val === undefined || Number.isNaN(val)) return '—'
  return metric.value === 'pb' ? val.toFixed(2) : val.toFixed(1)
}

const fmtPct = (val: number | null | undefined) => {
  if (val === null || val === undefined || Number.isNaN(val)) return '—'
  return `${val.toFixed(1)}%`
}

const pctColorClass = (pct: number | null) => {
  if (pct === null) return 'fill-mid'
  if (pct <= 20) return 'fill-low'
  if (pct >= 80) return 'fill-high'
  return 'fill-mid'
}

const pctTextClass = (pct: number | null) => {
  if (pct === null) return ''
  if (pct <= 20) return 'val-low'
  if (pct >= 80) return 'val-high'
  return ''
}

const l1Options = computed(() => {
  const set = new Set<string>()
  for (const it of items.value) {
    if (it.parent_l1) set.add(it.parent_l1)
  }
  return Array.from(set).sort((a, b) => a.localeCompare(b, 'zh-CN'))
})

const zoneCounts = computed(() => {
  let low = 0
  let mid = 0
  let high = 0
  for (const row of items.value) {
    const pct = getMetricVal(row, 'pct')
    if (pct === null) continue
    if (pct <= 20) low += 1
    else if (pct >= 80) high += 1
    else mid += 1
  }
  return { low, mid, high }
})

const lowestNames = computed(() =>
  [...items.value]
    .filter(r => (getMetricVal(r, 'pct') ?? 999) <= 20)
    .sort((a, b) => (getMetricVal(a, 'pct') ?? 999) - (getMetricVal(b, 'pct') ?? 999))
    .slice(0, 3)
    .map(r => `${r.industry}(${fmtPct(getMetricVal(r, 'pct'))})`)
    .join('、'),
)

const highestNames = computed(() =>
  [...items.value]
    .filter(r => (getMetricVal(r, 'pct') ?? -1) >= 80)
    .sort((a, b) => (getMetricVal(b, 'pct') ?? -1) - (getMetricVal(a, 'pct') ?? -1))
    .slice(0, 3)
    .map(r => `${r.industry}(${fmtPct(getMetricVal(r, 'pct'))})`)
    .join('、'),
)

const filteredItems = computed(() => {
  const kw = searchText.value.trim().toLowerCase()
  const list = items.value.filter(row => {
    const pct = getMetricVal(row, 'pct')
    if (zoneFilter.value === 'extreme' && (pct === null || pct > 10)) return false
    if (zoneFilter.value === 'low' && (pct === null || pct > 20)) return false
    if (zoneFilter.value === 'mid' && (pct === null || pct <= 20 || pct >= 80)) return false
    if (zoneFilter.value === 'high' && (pct === null || pct < 80)) return false
    if (level.value === 'l2' && selectedL1.value && row.parent_l1 !== selectedL1.value) return false
    if (kw) {
      const hit =
        row.industry.toLowerCase().includes(kw) ||
        (row.parent_l1 || '').toLowerCase().includes(kw)
      if (!hit) return false
    }
    return true
  })

  if (!sortKey.value || !sortOrder.value) {
    return list
  }

  const key = sortKey.value
  const order = sortOrder.value
  return list.sort((a, b) => {
    if (key === 'industry') {
      return compareNullableText(a.industry, b.industry, order)
    }
    if (key === 'stock_count') {
      return compareNullableNumber(a.stock_count, b.stock_count, order)
    }
    return compareNullableNumber(getMetricVal(a, key), getMetricVal(b, key), order)
  })
})

let summaryReqId = 0

const loadSummary = async () => {
  const reqId = ++summaryReqId
  const reqLevel = level.value
  const reqWindow = windowYears.value
  loading.value = true
  try {
    const res = await industryValuationService.getSummary(reqLevel, reqWindow)
    if (reqId !== summaryReqId || reqLevel !== level.value || reqWindow !== windowYears.value) return
    if (res.data?.status === 'success') {
      asofDate.value = res.data.data.asof_date || ''
      expectedAsofDate.value = res.data.data.expected_asof_date ?? null
      asofStale.value = Boolean(res.data.data.asof_stale)
      asofMissing.value = Boolean(res.data.data.asof_missing)
      staleReason.value = res.data.data.stale_reason ?? null
      availableFactors.value = res.data.data.available_factors || []
      scoringConfigHash.value = res.data.data.config_hash || ''
      items.value = res.data.data.items || []
    }
  } catch (e: any) {
    if (reqId !== summaryReqId) return
    ElMessage.error('加载行业估值统计失败: ' + userMessage(e, '请稍后重试'))
  } finally {
    if (reqId === summaryReqId) {
      loading.value = false
    }
  }
}

const handleRefresh = async () => {
  refreshing.value = true
  try {
    const res = await industryValuationService.refresh()
    if (res.data?.status === 'success') {
      ElMessage.success(res.data.message || '行业估值统计已刷新')
      await loadSummary()
    }
  } catch (e: any) {
    ElMessage.error('刷新失败: ' + userMessage(e, '请稍后重试'))
  } finally {
    refreshing.value = false
  }
}

// ── 历史走势弹窗与图表 ──
const historyPartialFactorMissing = computed(() =>
  Boolean(
    historyData.value &&
      !historyData.value.asof_stale &&
      historyData.value.available_factors &&
      historyData.value.available_factors.length > 0 &&
      historyData.value.available_factors.length < 2,
  ),
)

const historyFreshnessTitle = computed(() => {
  const hd = historyData.value
  if (!hd) return ''
  if (hd.asof_stale) {
    const exp = hd.expected_asof_date ? `（应为 ${hd.expected_asof_date}）` : ''
    const reason = hd.stale_reason ? ` [${hd.stale_reason}]` : ''
    return `行业历史估值缓存已过期${exp}${reason}，分位参考值已隐藏，已禁止基于过期数据更新锚点；请先点击主页面「刷新统计」重新计算。`
  }
  if (hd.asof_missing || historyPartialFactorMissing.value) {
    const availList = hd.available_factors || []
    const hasPb = availList.includes('pb')
    const hasPe = availList.includes('pe') || availList.includes('pe_ttm')
    const missingFactors: string[] = []
    if (!hasPb) missingFactors.push('PB')
    if (!hasPe) missingFactors.push('PE(TTM)')
    const avail = availList.length
      ? `当前可用因子：${availList.join(' / ').toUpperCase()}`
      : '当前暂无可用估值因子'
    const miss = missingFactors.length ? `缺少 ${missingFactors.join(' / ')} 截面数据；` : ''
    return `当前截至日行业历史估值数据不完整（${miss}${avail}）。`
  }
  return ''
})

const historyDialogTitle = computed(() => {
  if (!historyData.value) {
    return activeIndustry.value
      ? `${activeIndustry.value} — 近 ${windowYears.value} 年 ${metricLabel.value} 中位数走势`
      : '行业历史估值走势'
  }
  const prefix = level.value === 'l2' && historyData.value.parent_l1 ? `${historyData.value.parent_l1} · ` : ''
  return `${prefix}${historyData.value.industry} — 近 ${windowYears.value} 年 ${metricLabel.value} 中位数走势`
})

const refP0 = computed(() =>
  metric.value === 'pb' ? historyData.value?.summary?.pb_p0 ?? null : historyData.value?.summary?.pe_p0 ?? null,
)
const refP10 = computed(() =>
  metric.value === 'pb' ? historyData.value?.summary?.pb_p10 ?? null : historyData.value?.summary?.pe_p10 ?? null,
)
const refP20 = computed(() =>
  metric.value === 'pb' ? historyData.value?.summary?.pb_p20 ?? null : historyData.value?.summary?.pe_p20 ?? null,
)
const dashuSuggestedAnchor = computed(() => {
  if (refP0.value === null) return null
  const cap = metric.value === 'pb' ? 1.0 : 10.0
  const val = Math.min(refP0.value, cap)
  return Number(val.toFixed(metric.value === 'pb' ? 2 : 1))
})

const renderChart = () => {
  if (chartInstance) {
    chartInstance.dispose()
    chartInstance = null
  }
  if (!chartEl.value || !historyData.value || historyData.value.asof_stale) return
  const isLight = document.documentElement.getAttribute('data-theme') === 'light'
  const textColor = isLight ? '#475569' : '#94a3b8'
  const splitColor = isLight ? 'rgba(15,23,42,0.08)' : 'rgba(255,255,255,0.08)'

  const s = historyData.value.summary
  const dates = historyData.value.series.map(p => p.trade_date)
  const vals = historyData.value.series.map(p => (metric.value === 'pb' ? p.pb : p.pe))

  const p0 = metric.value === 'pb' ? s?.pb_p0 : s?.pe_p0
  const p10 = metric.value === 'pb' ? s?.pb_p10 : s?.pe_p10
  const p20 = metric.value === 'pb' ? s?.pb_p20 : s?.pe_p20
  const p50 = metric.value === 'pb' ? s?.pb_p50 : s?.pe_p50
  const p80 = metric.value === 'pb' ? s?.pb_p80 : s?.pe_p80
  const anchor = level.value === 'l2' ? (metric.value === 'pb' ? s?.pb_anchor : s?.pe_anchor) : null

  const markLineData: any[] = []
  if (p0 != null) {
    markLineData.push({
      yAxis: p0,
      name: `P0 区间最低 (${fmtVal(p0)})`,
      lineStyle: { color: '#14b8a6', type: 'dashed', width: 1.7 },
      label: { formatter: `P0 最低 ${fmtVal(p0)}`, color: '#14b8a6', position: 'insideStartBottom' },
    })
  }
  if (p10 != null) {
    markLineData.push({
      yAxis: p10,
      name: `P10 极低线 (${fmtVal(p10)})`,
      lineStyle: { color: '#06b6d4', type: 'dotted', width: 1.6 },
      label: { formatter: `P10 ${fmtVal(p10)}`, color: '#06b6d4', position: 'insideEndBottom' },
    })
  }
  if (p20 != null) {
    markLineData.push({
      yAxis: p20,
      name: `P20 低估线 (${fmtVal(p20)})`,
      lineStyle: { color: '#10b981', type: 'dashed', width: 1.4 },
      label: { formatter: `P20 ${fmtVal(p20)}`, color: '#10b981', position: 'insideEndTop' },
    })
  }
  if (p50 != null) {
    markLineData.push({
      yAxis: p50,
      name: `P50 中位数 (${fmtVal(p50)})`,
      lineStyle: { color: '#3b82f6', type: 'dashed', width: 1.4 },
      label: { formatter: `P50 ${fmtVal(p50)}`, color: '#3b82f6', position: 'insideEndTop' },
    })
  }
  if (p80 != null) {
    markLineData.push({
      yAxis: p80,
      name: `P80 高估线 (${fmtVal(p80)})`,
      lineStyle: { color: '#ef4444', type: 'dashed', width: 1.4 },
      label: { formatter: `P80 ${fmtVal(p80)}`, color: '#ef4444', position: 'insideEndTop' },
    })
  }
  if (anchor != null) {
    markLineData.push({
      yAxis: anchor,
      name: `系统锚点 (${fmtVal(anchor)})`,
      lineStyle: { color: '#a855f7', type: 'solid', width: 1.6 },
      label: { formatter: `锚点 ${fmtVal(anchor)}`, color: '#a855f7', position: 'insideStartTop' },
    })
  }

  chartInstance = echarts.init(chartEl.value)
  chartInstance.setOption({
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      formatter: (params: any) => {
        const pt = Array.isArray(params) ? params[0] : params
        if (!pt) return ''
        return `${pt.axisValue}<br/>${metricLabel.value} 中位数：<strong>${fmtVal(pt.value)}</strong>`
      },
    },
    grid: { left: 48, right: 24, top: 24, bottom: 32 },
    xAxis: {
      type: 'category',
      data: dates,
      axisLabel: { color: textColor, fontSize: 11 },
      axisLine: { lineStyle: { color: splitColor } },
    },
    yAxis: {
      type: 'value',
      scale: true,
      axisLabel: { color: textColor, fontSize: 11 },
      splitLine: { lineStyle: { color: splitColor } },
    },
    series: [
      {
        name: metricLabel.value,
        type: 'line',
        data: vals,
        showSymbol: false,
        smooth: false,
        lineStyle: { color: '#60a5fa', width: 2 },
        areaStyle: {
          color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: 'rgba(59, 130, 246, 0.22)' },
            { offset: 1, color: 'rgba(59, 130, 246, 0.01)' },
          ]),
        },
        markLine: {
          symbol: ['none', 'none'],
          silent: true,
          data: markLineData,
        },
      },
    ],
  })
}

let historySessionId = 0
const historyLoadedKey = ref('')

const currentHistoryKey = computed(() =>
  activeIndustry.value ? `${level.value}:${activeIndustry.value}:${windowYears.value}` : '',
)
const historyMatchesCurrent = computed(() =>
  Boolean(
    historyData.value &&
      !historyLoading.value &&
      !historyLoadError.value &&
      !historyData.value.asof_stale &&
      historyLoadedKey.value &&
      historyLoadedKey.value === currentHistoryKey.value,
  ),
)

const disposeHistoryChart = () => {
  if (chartInstance) {
    chartInstance.dispose()
    chartInstance = null
  }
}

const resetHistoryState = () => {
  historyData.value = null
  historyLoadedKey.value = ''
  historyLoadError.value = ''
  historySnapshotHash.value = ''
  historySnapshotAnchorKey.value = ''
  anchorDraft.value = 0
  disposeHistoryChart()
}

const loadHistoryFor = async (industryName: string) => {
  const sessionId = ++historySessionId
  const reqLevel = level.value
  const reqWindow = windowYears.value
  const reqKey = `${reqLevel}:${industryName}:${reqWindow}`
  activeIndustry.value = industryName
  historyVisible.value = true
  historyLoading.value = true
  historySnapshotMetric.value = metric.value
  resetHistoryState()
  try {
    const res = await industryValuationService.getHistory(reqLevel, industryName, reqWindow)
    if (
      sessionId !== historySessionId ||
      !historyVisible.value ||
      reqLevel !== level.value ||
      reqWindow !== windowYears.value ||
      industryName !== activeIndustry.value
    ) {
      return
    }
    if (res.data?.status === 'success') {
      historyData.value = res.data.data
      historyLoadedKey.value = reqKey
      historySnapshotHash.value = res.data.data.config_hash || ''
      historySnapshotAnchorKey.value = res.data.data.anchor_key || ''
      historySnapshotMetric.value = metric.value
      if (res.data.data.asof_stale) {
        anchorDraft.value = 0
      } else {
        const curAnchor = metric.value === 'pb' ? res.data.data.summary?.pb_anchor : res.data.data.summary?.pe_anchor
        const p20Val = metric.value === 'pb' ? res.data.data.summary?.pb_p20 : res.data.data.summary?.pe_p20
        anchorDraft.value = Number((curAnchor ?? p20Val ?? 1.0).toFixed(metric.value === 'pb' ? 2 : 1))
      }
      await nextTick()
      if (sessionId === historySessionId && historyVisible.value) {
        renderChart()
      }
    } else {
      historyLoadError.value = (res.data as any)?.message || '服务端返回异常状态'
    }
  } catch (e: any) {
    if (sessionId !== historySessionId || !historyVisible.value) return
    const msg = userMessage(e, '请稍后重试')
    historyLoadError.value = msg
    ElMessage.error('加载行业历史走势失败: ' + msg)
  } finally {
    if (sessionId === historySessionId) {
      historyLoading.value = false
    }
  }
}

const openHistory = async (row: IndustryValuationItem) => {
  await loadHistoryFor(row.industry)
}

const handleApplyAnchor = async () => {
  if (
    applyingAnchor.value ||
    !historyMatchesCurrent.value ||
    !historyData.value ||
    historyData.value.asof_stale ||
    historyLoadError.value ||
    !anchorDraft.value ||
    anchorDraft.value <= 0
  ) {
    return
  }
  // 确认前一次性捕获标的、因子、归一化数值、哈希与编辑会话，避免异步等待/精度截断造成显示与落盘不一致
  const snapMetric = historySnapshotMetric.value || metric.value
  const decimals = snapMetric === 'pb' ? 2 : 1
  const normalizedVal = Number(Number(anchorDraft.value).toFixed(decimals))
  if (!Number.isFinite(normalizedVal) || normalizedVal <= 0) return
  const snap = {
    industry: activeIndustry.value,
    ak: historySnapshotAnchorKey.value || historyData.value.anchor_key,
    metric: snapMetric,
    apiMetric: (snapMetric === 'pb' ? 'pb' : 'pe_ttm') as 'pb' | 'pe_ttm',
    value: normalizedVal,
    hash: historySnapshotHash.value || historyData.value.config_hash || undefined,
    sessionId: historySessionId,
  }
  try {
    await ElMessageBox.confirm(
      `确认将「${snap.ak}」的 ${snap.metric === 'pb' ? 'PB' : 'PE(TTM)'} 估值锚点更新为 ${snap.value}？（将自动备份原 scoring.yaml）`,
      '确认更新行业估值锚点',
      { type: 'warning', confirmButtonText: '确认更新', cancelButtonText: '取消' },
    )
  } catch {
    return
  }

  if (applyingAnchor.value || historySessionId !== snap.sessionId || !historyVisible.value) {
    return
  }

  applyingAnchor.value = true
  try {
    const res = await industryValuationService.applyAnchor(
      snap.ak,
      snap.apiMetric,
      snap.value,
      snap.hash,
    )
    if (res.data?.status === 'success') {
      const newHash = res.data.data?.config_hash
      const persistedVal = typeof res.data.data?.value === 'number' ? res.data.data.value : snap.value
      if (newHash) {
        scoringConfigHash.value = newHash
      }
      if (historySessionId === snap.sessionId && historyData.value) {
        if (newHash) {
          historySnapshotHash.value = newHash
          historyData.value.config_hash = newHash
        }
        anchorDraft.value = persistedVal
        if (historyData.value.summary) {
          if (snap.metric === 'pb') historyData.value.summary.pb_anchor = persistedVal
          else historyData.value.summary.pe_anchor = persistedVal
          renderChart()
        }
      }
      ElMessage.success(res.data.message || '锚点已更新')
      await loadSummary()
    }
  } catch (e: any) {
    if (e?.response?.status === 409) {
      ElMessage.warning('配置版本已变化（409 冲突），正在刷新最新锚点数据，请核对后重新确认')
      void loadSummary()
      if (historyVisible.value && historySessionId === snap.sessionId && snap.industry) {
        void loadHistoryFor(snap.industry)
      }
      return
    }
    ElMessage.error('更新锚点失败: ' + userMessage(e, '请稍后重试'))
  } finally {
    applyingAnchor.value = false
  }
}

watch(historyVisible, (vis) => {
  if (!vis) {
    historySessionId += 1
    historyLoading.value = false
    resetHistoryState()
  }
})

watch([level, windowYears], ([newLevel, newWin], [oldLevel, oldWin]) => {
  selectedL1.value = ''
  if (newLevel === 'l1' && sortKey.value === 'anchor') {
    resetSort()
  }
  items.value = []
  loadSummary()
  if (historyVisible.value) {
    if (newLevel !== oldLevel) {
      historyVisible.value = false
      activeIndustry.value = ''
    } else if (newWin !== oldWin && activeIndustry.value) {
      void loadHistoryFor(activeIndustry.value)
    }
  }
})

watch(metric, () => {
  if (historyVisible.value && historyData.value) {
    historySessionId += 1
    historySnapshotMetric.value = metric.value
    if (historyData.value.asof_stale) {
      anchorDraft.value = 0
    } else {
      const curAnchor = metric.value === 'pb' ? historyData.value.summary?.pb_anchor : historyData.value.summary?.pe_anchor
      const p20Val = metric.value === 'pb' ? historyData.value.summary?.pb_p20 : historyData.value.summary?.pe_p20
      anchorDraft.value = Number((curAnchor ?? p20Val ?? 1.0).toFixed(metric.value === 'pb' ? 2 : 1))
    }
    renderChart()
  }
})

onMounted(() => {
  headerCenterReady.value = !!document.getElementById('header-center-slot')
  headerRightReady.value = !!document.getElementById('header-right-slot')
  loadSummary()
})

onActivated(() => {
  headerCenterReady.value = !!document.getElementById('header-center-slot')
  headerRightReady.value = !!document.getElementById('header-right-slot')
})

onDeactivated(() => {
  headerCenterReady.value = false
  headerRightReady.value = false
})

onBeforeUnmount(() => {
  if (chartInstance) {
    chartInstance.dispose()
    chartInstance = null
  }
})
</script>

<style scoped>
.iv-page {
  display: flex;
  flex-direction: column;
  gap: 14px;
  width: 100%;
}
.mono {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}
.muted { color: var(--text-muted); }
.strong { font-weight: 600; color: var(--text-color); }
.val-p0 { color: #14b8a6; font-weight: 700; }
.val-extreme { color: #06b6d4; font-weight: 600; }
.val-low { color: var(--success-color, #30d158); font-weight: 600; }
.val-high { color: var(--danger-color, #ff453a); font-weight: 600; }

/* ── Header Controls ── */
.iv-header-controls {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}

.iv-asof-chip {
  font-size: 11.5px;
  color: var(--text-muted);
  padding: 3px 9px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid var(--border-color);
}
.iv-fallback-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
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
}
.action-btn:disabled { opacity: 0.45; cursor: not-allowed; }
.action-btn--primary {
  background: var(--primary-color);
  border-color: transparent;
  color: #fff;
  font-weight: 600;
}

/* ── KPI Cards & Panel（统一全站样式） ── */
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
}
.dcs-kpi-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.dcs-kpi-label { font-size: 12.5px; font-weight: 600; color: var(--text-secondary); }
.dcs-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
}
.pill-info { color: var(--primary-color); background: rgba(10, 132, 255, 0.12); }
.pill-neg { color: var(--success-color, #30d158); background: rgba(48, 209, 88, 0.12); }
.pill-pos { color: var(--danger-color, #ff453a); background: rgba(255, 69, 58, 0.12); }
.dcs-kpi-primary {
  font-size: 20px;
  font-weight: 700;
  color: var(--text-color);
  display: flex;
  align-items: baseline;
  gap: 6px;
}
.dcs-kpi-primary small { font-size: 12px; font-weight: 500; color: var(--text-secondary); }
.dcs-kpi-foot { margin: 0; font-size: 11.5px; color: var(--text-muted); line-height: 1.5; }

/* ── P0/P10/P20/P50/P80 含义图解条 ── */
.iv-guide-bar {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 10px;
  padding: 12px 16px;
  border-radius: 12px;
  background: var(--card-bg);
  border: 1px solid var(--border-color);
}
.iv-guide-item {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.iv-guide-badge {
  width: fit-content;
  font-size: 11.5px;
  font-weight: 700;
  padding: 2px 8px;
  border-radius: 6px;
}
.badge-p0 { color: #14b8a6; background: rgba(20, 184, 166, 0.16); }
.badge-extreme { color: #06b6d4; background: rgba(6, 182, 212, 0.14); }
.badge-low { color: #10b981; background: rgba(16, 185, 129, 0.14); }
.badge-mid { color: #3b82f6; background: rgba(59, 130, 246, 0.14); }
.badge-high { color: #ef4444; background: rgba(239, 68, 68, 0.14); }
.iv-guide-desc {
  font-size: 12px;
  line-height: 1.55;
  color: var(--text-secondary);
}
.iv-guide-desc strong { color: var(--text-color); font-weight: 600; }

/* ── Main Panel & Table ── */
.dcs-panel {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  box-shadow: var(--glass-shadow);
  padding: 16px 18px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.dcs-panel-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border-color);
}
.iv-head-left { display: flex; flex-direction: column; gap: 2px; }
.dcs-panel-title { font-size: 13.5px; font-weight: 600; color: var(--text-color); }
.dcs-panel-sub { font-size: 11.5px; color: var(--text-muted); }
.iv-table-filters { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

.iv-table-wrap {
  max-height: 580px;
}
.iv-row { cursor: pointer; }
.iv-row.is-active { background: rgba(10, 132, 255, 0.08); }
.num-col { text-align: right !important; }

.iv-ind-cell { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.iv-ind-name { font-weight: 600; color: var(--text-color); }
.iv-l1-tag {
  font-size: 10.5px;
  color: var(--text-muted);
  background: rgba(128, 128, 128, 0.12);
  padding: 1px 6px;
  border-radius: 4px;
}

.iv-pct-cell { display: flex; align-items: center; gap: 8px; }
.iv-pct-track {
  flex: 1;
  height: 7px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.16);
  overflow: hidden;
  min-width: 60px;
}
.iv-pct-fill { height: 100%; border-radius: 999px; }
.fill-low { background: #10b981; }
.fill-mid { background: #3b82f6; }
.fill-high { background: #ef4444; }
.iv-pct-text { min-width: 44px; text-align: right; font-size: 12px; }

.anchor-explicit { color: #a855f7; font-weight: 600; }
.anchor-def-tag {
  margin-left: 4px;
  font-size: 10px;
  color: var(--text-muted);
}
.iv-link-btn {
  border: 0;
  background: transparent;
  color: var(--primary-color);
  font-size: 12px;
  cursor: pointer;
  font-family: inherit;
}

/* ── Empty State ── */
.iv-empty-panel { align-items: center; text-align: center; padding: 40px 20px; }
.iv-empty-title { margin: 0; font-size: 15px; font-weight: 600; color: var(--text-color); }
.iv-empty-sub { margin: 0; font-size: 12.5px; color: var(--text-secondary); max-width: 560px; }

/* ── History Dialog ── */
.iv-dialog-body { display: flex; flex-direction: column; gap: 14px; }
.iv-summary-strip {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(110px, 1fr));
  gap: 10px;
}
.iv-ss-item {
  padding: 10px 12px;
  border-radius: 9px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.025);
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.iv-ss-label { font-size: 11px; color: var(--text-muted); }
.iv-ss-val { font-size: 16px; color: var(--text-color); }
.iv-chart-box { width: 100%; height: 340px; }

.iv-apply-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
  padding-top: 12px;
  border-top: 1px solid var(--border-color);
}
.iv-apply-left, .iv-apply-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.iv-apply-label { font-size: 12.5px; color: var(--text-secondary); }
.iv-chip-btn {
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.05);
  color: var(--text-color);
  border-radius: 6px;
  padding: 3px 9px;
  font-size: 12px;
  cursor: pointer;
  font-family: inherit;
}
.iv-chip-btn:hover { background: rgba(10, 132, 255, 0.14); border-color: var(--primary-color); }
.iv-chip-btn--accent {
  border-color: rgba(6, 182, 212, 0.45);
  background: rgba(6, 182, 212, 0.12);
  color: #06b6d4;
  font-weight: 600;
}
.iv-draft-input {
  width: 80px;
  height: 30px;
  padding: 0 8px;
  border-radius: 7px;
  border: 1px solid var(--border-color);
  background: transparent;
  color: var(--text-color);
  font-size: 13px;
  text-align: right;
}

@media (max-width: 960px) {
  .dcs-grid-3, .iv-guide-bar { grid-template-columns: 1fr; }
}
</style>
