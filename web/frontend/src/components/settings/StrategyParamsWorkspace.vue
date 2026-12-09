<template>
  <div class="spw-root" v-loading="loading">
    <!-- ── 顶部说明与单策略边界指引 ── -->
    <div class="spw-intro-bar">
      <p class="spw-intro-text">
        管理全站共享的<strong>仓位基准、打分权重、股票排雷与行业估值锚点</strong>；所有参数均以可视化表单校验后原子保存。
      </p>
      <button type="button" class="spw-link-btn" @click="goStrategyConfig">
        单策略买卖与止盈规则 →
      </button>
    </div>

    <!-- ── 顶部 3 列 KPI 概览卡（与数据总览 / 账户管理 / 券商管理样式统一） ── -->
    <div class="dcs-grid-3">
      <!-- KPI 1: 目标仓位试算 -->
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">目标仓位试算</span>
          <span :class="['dcs-pill', positionInvalid ? 'pill-pos' : 'pill-info']">
            {{ positionInvalid ? 'PB 区间冲突' : (marketPb !== null ? `市场 PB ${marketPb.toFixed(2)}` : '公式就绪') }}
          </span>
        </div>
        <div class="dcs-kpi-primary mono">
          <template v-if="!positionInvalid && liveTargetPosition !== null">
            {{ (liveTargetPosition * 100).toFixed(1) }}%
            <small>当前建议仓位</small>
          </template>
          <template v-else-if="positionInvalid">
            —
            <small>PB 底部需小于平均 PB</small>
          </template>
          <template v-else>
            {{ globalForm.maxPositionPct.toFixed(0) }}%
            <small>最大仓位上限</small>
          </template>
        </div>
        <div class="dcs-kpi-meta">
          PB 区间 <strong class="mono">{{ globalForm.pbBottom.toFixed(2) }} ~ {{ globalForm.pbAverage.toFixed(2) }}</strong>
          · 现金留存 <strong class="mono">{{ (100 - globalForm.maxPositionPct).toFixed(0) }}%</strong>
        </div>
        <p class="dcs-kpi-foot">
          <template v-if="fxStatus?.latest_settle">
            上交所港股通结算汇率 <span class="mono">{{ fxStatus.effective_rate.toFixed(5) }}</span>（{{ formatFxDate(fxStatus.latest_settle.trade_date) }}）
          </template>
          <template v-else>
            港股通汇率自动取上交所每日结算价（当前 <span class="mono">{{ fxStatus ? fxStatus.effective_rate.toFixed(4) : '0.9200' }}</span>）
          </template>
        </p>
      </article>

      <!-- KPI 2: 打分模型权重 -->
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">打分权重与入池门槛</span>
          <span :class="['dcs-pill', weightValid ? 'pill-neg' : 'pill-pos']">
            合计 {{ weightSumPct.toFixed(0) }}%
          </span>
        </div>
        <div class="dcs-kpi-primary mono">
          ≥ {{ scoringForm.minTotalScore }} 分
          <small>优选池最低总分</small>
        </div>
        <div class="spw-weight-bar" aria-label="因子权重分布">
          <span class="wb-seg wb-pb" :style="{ width: `${Math.max(0, scoringForm.weightPbPct)}%` }" />
          <span class="wb-seg wb-pe" :style="{ width: `${Math.max(0, scoringForm.weightPePct)}%` }" />
          <span class="wb-seg wb-low" :style="{ width: `${Math.max(0, scoringForm.weightLowPct)}%` }" />
        </div>
        <p class="dcs-kpi-foot mono">
          PB {{ scoringForm.weightPbPct }}% · PE {{ scoringForm.weightPePct }}% · 1Y低点 {{ scoringForm.weightLowPct }}%
        </p>
      </article>

      <!-- KPI 3: 行业锚点与股票排雷 -->
      <article class="dcs-kpi-card">
        <div class="dcs-kpi-head">
          <span class="dcs-kpi-label">行业锚点与股票排雷</span>
          <span :class="['dcs-pill', hasChanges ? 'pill-warn' : 'pill-neutral']">
            {{ hasChanges ? `${changeSections.length} 项待保存` : '已同步' }}
          </span>
        </div>
        <div class="dcs-kpi-primary mono">
          {{ customPbCount }} / {{ customPeCount }}
          <small>PB / PE 自定义行业</small>
        </div>
        <div class="dcs-kpi-meta">
          商誉 ≤ <strong class="mono">{{ scoringForm.goodwillMaxPct }}%</strong>
          · 质押 ≤ <strong class="mono">{{ scoringForm.pledgeMaxPct }}%</strong>
        </div>
        <p class="dcs-kpi-foot">
          {{ scoringForm.excludeSt ? '已剔除 ST/*ST' : '未剔除 ST' }} ·
          {{ scoringForm.debtRatioCondition === 'below_industry_median' ? '负债率低于行业中位数' : '负债率不限' }} ·
          {{ scoringForm.treatMissingAsPass ? '缺数据放行' : '缺数据拦截' }}
        </p>
      </article>
    </div>

    <!-- ── 面板 1：全局仓位基准 ── -->
    <section class="dcs-panel">
      <div class="dcs-panel-head">
        <div class="spw-head-left">
          <span class="dcs-panel-title">全局仓位基准</span>
          <span v-if="globalDirty" class="spw-dirty-dot">未保存</span>
        </div>
        <span class="dcs-panel-sub">目标仓位 = (市场平均PB - 当前PB) / (市场平均PB - PB底部) × 最大仓位</span>
      </div>

      <div class="spw-two-col">
        <!-- 左侧表单 -->
        <div class="spw-form-col">
          <div class="spw-field">
            <div class="spw-field-label">
              <span>PB 底部（满仓线）</span>
              <span class="spw-field-hint">全市场 PB ≤ 此值时达到最大仓位</span>
            </div>
            <el-input-number
              v-model="globalForm.pbBottom"
              :precision="2"
              :step="0.05"
              :min="0.5"
              :max="3.0"
              size="small"
            />
          </div>

          <div class="spw-field">
            <div class="spw-field-label">
              <span>市场平均 PB（空仓线）</span>
              <span class="spw-field-hint">全市场 PB ≥ 此值时目标仓位归零</span>
            </div>
            <el-input-number
              v-model="globalForm.pbAverage"
              :precision="2"
              :step="0.05"
              :min="1.0"
              :max="5.0"
              size="small"
            />
          </div>

          <div v-if="positionInvalid" class="spw-inline-error">
            PB 底部（{{ globalForm.pbBottom.toFixed(2) }}）必须小于市场平均 PB（{{ globalForm.pbAverage.toFixed(2) }}）
          </div>

          <div class="spw-field spw-field--slider">
            <div class="spw-field-label">
              <span>最大仓位上限</span>
              <span class="spw-field-hint">保留 <strong class="mono">{{ (100 - globalForm.maxPositionPct).toFixed(0) }}%</strong> 现金应对极端波动</span>
            </div>
            <div class="spw-slider-row">
              <el-slider
                v-model="globalForm.maxPositionPct"
                :min="50"
                :max="100"
                :step="5"
                :show-tooltip="false"
                style="flex: 1"
              />
              <span class="spw-slider-val mono">{{ globalForm.maxPositionPct }}%</span>
            </div>
          </div>
        </div>

        <!-- 右侧实时仓位试算阶梯 -->
        <div class="spw-preview-box">
          <div class="spw-preview-head">
            <span class="spw-preview-title">实时仓位阶梯试算</span>
            <span class="spw-preview-sub">拖动参数即时更新</span>
          </div>
          <div class="spw-ladder">
            <div
              v-for="row in positionLadder"
              :key="row.label"
              :class="['spw-ladder-row', { 'is-current': row.isCurrent }]"
            >
              <span class="spw-ladder-pb mono">
                {{ row.label }}
                <em v-if="row.isCurrent" class="spw-cur-badge">当前</em>
              </span>
              <div class="spw-ladder-track">
                <div class="spw-ladder-fill" :style="{ width: `${row.pct}%` }" />
              </div>
              <span class="spw-ladder-pct mono">{{ row.pct.toFixed(1) }}%</span>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- ── 面板 2：打分权重、入池门槛与分档阶梯 ── -->
    <section class="dcs-panel">
      <div class="dcs-panel-head">
        <div class="spw-head-left">
          <span class="dcs-panel-title">打分模型权重与优选池门槛</span>
          <span v-if="weightsDirty" class="spw-dirty-dot">未保存</span>
        </div>
        <div class="spw-head-right">
          <span :class="['dcs-pill', weightValid ? 'pill-neg' : 'pill-pos']">
            权重合计 {{ weightSumPct.toFixed(0) }}%
          </span>
          <button
            v-if="!weightValid && weightSumPct > 0"
            type="button"
            class="spw-mini-btn"
            @click="normalizeWeights"
          >
            按比例归一化为 100%
          </button>
        </div>
      </div>

      <div class="spw-weights-grid">
        <div class="spw-weight-card">
          <div class="spw-wc-top">
            <span class="spw-wc-dot wb-pb" />
            <span class="spw-wc-name">PB 估值因子</span>
            <span class="spw-wc-val mono">{{ scoringForm.weightPbPct }}%</span>
          </div>
          <el-slider v-model="scoringForm.weightPbPct" :min="0" :max="100" :step="5" :show-tooltip="false" />
          <span class="spw-field-hint">相对行业 PB 锚点越低得分越高</span>
        </div>

        <div class="spw-weight-card">
          <div class="spw-wc-top">
            <span class="spw-wc-dot wb-pe" />
            <span class="spw-wc-name">PE(TTM) 估值因子</span>
            <span class="spw-wc-val mono">{{ scoringForm.weightPePct }}%</span>
          </div>
          <el-slider v-model="scoringForm.weightPePct" :min="0" :max="100" :step="5" :show-tooltip="false" />
          <span class="spw-field-hint">相对行业 PE 锚点越低得分越高</span>
        </div>

        <div class="spw-weight-card">
          <div class="spw-wc-top">
            <span class="spw-wc-dot wb-low" />
            <span class="spw-wc-name">距一年低点涨幅</span>
            <span class="spw-wc-val mono">{{ scoringForm.weightLowPct }}%</span>
          </div>
          <el-slider v-model="scoringForm.weightLowPct" :min="0" :max="100" :step="5" :show-tooltip="false" />
          <span class="spw-field-hint">离近一年低点越近安全边际越高</span>
        </div>
      </div>

      <div class="spw-threshold-row">
        <div class="spw-field-label">
          <span>优选池最低入池总分</span>
          <span class="spw-field-hint">综合加权得分达到该分数才进入每日候选优选池（范围 0 ~ 100）</span>
        </div>
        <div class="spw-inline-ctrl">
          <el-input-number
            v-model="scoringForm.minTotalScore"
            :min="0"
            :max="100"
            :step="5"
            :precision="0"
            size="small"
          />
          <span class="spw-unit">分</span>
        </div>
      </div>
    </section>

    <!-- ── 面板 3：股票排雷 ── -->
    <section class="dcs-panel">
      <div class="dcs-panel-head">
        <div class="spw-head-left">
          <span class="dcs-panel-title">股票排雷</span>
          <span v-if="riskDirty" class="spw-dirty-dot">未保存</span>
        </div>
        <span class="dcs-panel-sub">命中财务风险红线或硬性剔除条件的标的会在选股阶段自动标记或剔除</span>
      </div>

      <div class="spw-two-col">
        <!-- 左：财务风险红线 -->
        <div class="spw-subcard">
          <div class="spw-subcard-title">财务风险红线</div>

          <div class="spw-field">
            <div class="spw-field-label">
              <span>商誉 + 无形资产占总资产上限</span>
              <span class="spw-field-hint">超过此比例视为资产减值风险</span>
            </div>
            <div class="spw-inline-ctrl">
              <el-input-number v-model="scoringForm.goodwillMaxPct" :min="0" :max="100" :step="5" :precision="1" size="small" />
              <span class="spw-unit">%</span>
            </div>
          </div>

          <div class="spw-field">
            <div class="spw-field-label">
              <span>控股股东股权质押比例上限</span>
              <span class="spw-field-hint">超过此比例视为流动性/爆仓风险</span>
            </div>
            <div class="spw-inline-ctrl">
              <el-input-number v-model="scoringForm.pledgeMaxPct" :min="0" :max="100" :step="5" :precision="1" size="small" />
              <span class="spw-unit">%</span>
            </div>
          </div>

          <div class="spw-field">
            <div class="spw-field-label">
              <span>资产负债率过滤</span>
              <span class="spw-field-hint">按一级行业对比，筛除高杠杆标的</span>
            </div>
            <el-select v-model="scoringForm.debtRatioCondition" size="small" style="width: 170px">
              <el-option label="低于行业中位数" value="below_industry_median" />
              <el-option label="暂不限制" value="disabled" />
            </el-select>
          </div>
        </div>

        <!-- 右：标的剔除与缺数策略 -->
        <div class="spw-subcard">
          <div class="spw-subcard-title">硬性剔除与缺数处理</div>

          <div class="spw-field">
            <div class="spw-field-label">
              <span>自动剔除 ST / *ST 股票</span>
              <span class="spw-field-hint">名称包含 ST 或退市整理标识直接排除出候选池</span>
            </div>
            <el-switch v-model="scoringForm.excludeSt" />
          </div>

          <div class="spw-field">
            <div class="spw-field-label">
              <span>最低股价 / 最低市值过滤</span>
              <span class="spw-field-hint">设为 0 表示不限制</span>
            </div>
            <div class="spw-inline-ctrl">
              <el-input-number v-model="scoringForm.minPrice" :min="0" :step="1" :precision="1" size="small" style="width: 105px" />
              <span class="spw-unit">元</span>
              <el-input-number v-model="scoringForm.minMarketCap" :min="0" :step="10" :precision="0" size="small" style="width: 110px" />
              <span class="spw-unit">亿</span>
            </div>
          </div>

          <div class="spw-field">
            <div class="spw-field-label">
              <span>缺失风险数据时默认放行</span>
              <span class="spw-field-hint">开启后未扫描财务风险的标的仍可参与打分</span>
            </div>
            <el-switch v-model="scoringForm.treatMissingAsPass" />
          </div>
        </div>
      </div>
    </section>

    <!-- ── 面板 4：行业估值锚点（PB / PE 双模式 · 三栏紧凑卡片布局） ── -->
    <section class="dcs-panel">
      <div class="dcs-panel-head">
        <div class="spw-head-left">
          <span class="dcs-panel-title">行业估值锚点</span>
          <div class="spw-seg-bar spw-seg-bar--compact">
            <button
              type="button"
              :class="['spw-seg-btn', { active: anchorMode === 'pb' }]"
              @click="anchorMode = 'pb'"
            >
              PB 锚点（{{ customPbCount }}）
            </button>
            <button
              type="button"
              :class="['spw-seg-btn', { active: anchorMode === 'pe' }]"
              @click="anchorMode = 'pe'"
            >
              PE(TTM) 锚点（{{ customPeCount }}）
            </button>
          </div>
          <span class="dcs-panel-sub">自动同步「数据中心 → 行业分类」最新层级</span>
          <span v-if="anchorsDirty" class="spw-dirty-dot">未保存</span>
        </div>

        <div class="spw-default-anchor-ctrl">
          <span class="spw-field-hint">
            未配置行业默认 {{ anchorMode === 'pb' ? 'PB' : 'PE' }} 锚点
          </span>
          <input
            v-if="anchorMode === 'pb'"
            v-model.number="scoringForm.pbAnchorDefault"
            type="number"
            step="0.1"
            min="0"
            class="spw-num-input spw-num-input--head mono"
          />
          <input
            v-else
            v-model.number="scoringForm.peAnchorDefault"
            type="number"
            step="0.5"
            min="0"
            class="spw-num-input spw-num-input--head mono"
          />
        </div>
      </div>

      <div v-if="industryWarning" class="spw-warning-banner">
        {{ industryWarning }}
      </div>

      <!-- 工具栏：筛选胶囊 + 一级行业 + 搜索 -->
      <div class="spw-anchor-toolbar">
        <div class="spw-seg-bar spw-seg-bar--compact">
          <button
            type="button"
            :class="['spw-seg-btn', { active: anchorFilter === 'all' }]"
            @click="anchorFilter = 'all'"
          >
            全部 ({{ totalL2Count }})
          </button>
          <button
            type="button"
            :class="['spw-seg-btn', { active: anchorFilter === 'custom' }]"
            @click="anchorFilter = 'custom'"
          >
            仅看已自定义 ({{ anchorMode === 'pb' ? customPbCount : customPeCount }})
          </button>
          <button
            type="button"
            :class="['spw-seg-btn', { active: anchorFilter === 'default' }]"
            @click="anchorFilter = 'default'"
          >
            仅看默认值
          </button>
        </div>

        <div class="spw-anchor-filters">
          <el-select v-model="selectedL1" clearable placeholder="筛选一级行业" size="small" style="width: 150px">
            <el-option v-for="l1 in l1Options" :key="l1" :label="l1" :value="l1" />
          </el-select>
          <el-input
            v-model="anchorSearch"
            placeholder="搜索一/二级行业..."
            clearable
            size="small"
            style="width: 210px"
          />
        </div>
      </div>

      <!-- 三栏瀑布流卡片：按二级行业数量降序排列，纯数字直填无加减号 -->
      <div v-if="filteredAnchorGroups.length > 0" class="spw-anchor-masonry">
        <div v-for="group in filteredAnchorGroups" :key="group.l1" class="spw-l1-card">
          <div class="spw-l1-head">
            <span class="spw-l1-name">{{ group.l1 }}</span>
            <span class="spw-l1-count mono">
              <template v-if="groupCustomCount(group) > 0">
                <strong class="spw-l1-custom">{{ groupCustomCount(group) }}</strong> /
              </template>
              {{ group.children.length }}
            </span>
          </div>
          <div class="spw-l2-list">
            <div
              v-for="child in group.children"
              :key="`${group.l1}-${child.l2}`"
              :class="[
                'spw-l2-row',
                {
                  'is-default': isUsingDefault(child.anchor_key),
                  'is-modified': isAnchorModified(child.anchor_key),
                },
              ]"
            >
              <div class="spw-l2-label" :title="child.anchor_key !== child.l2 ? `${child.l2} → ${child.anchor_key}` : child.l2">
                <span class="spw-l2-name">{{ child.l2 }}</span>
                <span v-if="child.anchor_key !== child.l2" class="alias-hint">→{{ child.anchor_key }}</span>
              </div>
              <div class="spw-l2-ctrl">
                <template v-if="!isFirstOccurrence(child.anchor_key, child.l2)">
                  <span class="shared-value mono">{{ currentAnchorVal(child.anchor_key).toFixed(1) }}</span>
                  <span class="shared-hint">共享</span>
                </template>
                <template v-else>
                  <input
                    type="number"
                    :step="anchorMode === 'pb' ? '0.1' : '0.5'"
                    min="0"
                    :value="currentAnchorVal(child.anchor_key)"
                    @input="onAnchorInput(child.anchor_key, $event)"
                    :class="['spw-num-input mono', { 'is-custom': !isUsingDefault(child.anchor_key) }]"
                  />
                  <button
                    v-if="!isUsingDefault(child.anchor_key)"
                    type="button"
                    class="spw-reset-icon"
                    title="恢复默认锚点"
                    @click="resetAnchorToDefault(child.anchor_key)"
                  >
                    ↺
                  </button>
                </template>
              </div>
            </div>
          </div>
        </div>
      </div>
      <div v-else-if="!loading && !industryWarning" class="spw-empty-hint">
        没有符合条件的行业
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import api, { userMessage } from '../../api'
import {
  settingsService,
  type FxRatesStatus,
  type IndustryAnchorGroup,
  type ScoringBucketItem,
  type ScoringConfigUpdatePayload,
  type ScoringTierItem,
} from '../../services/settings'

const router = useRouter()

const loading = ref(false)
const saving = ref(false)
const marketPb = ref<number | null>(null)
const fxStatus = ref<FxRatesStatus | null>(null)
const industryWarning = ref('')
const industryGroups = ref<IndustryAnchorGroup[]>([])
const firstOccurrenceL2 = new Map<string, string>()

// 历史 yaml 里可能存在但当前 stock_industry 未展示的锚点 key（保存时原样保留，防止数据丢失）
const orphanPbAnchors = ref<Record<string, number>>({})
const orphanPeAnchors = ref<Record<string, number>>({})
const configHash = ref<string | undefined>(undefined)

// 表单 1：system_settings 中的全局仓位基准参数
const globalForm = reactive({
  pbBottom: 1.0,
  pbAverage: 2.5,
  maxPositionPct: 95,
})

const formatFxDate = (raw?: string | null) => {
  if (!raw) return ''
  if (raw.length === 8) return `${raw.slice(0, 4)}-${raw.slice(4, 6)}-${raw.slice(6, 8)}`
  return raw
}

// 表单 2：scoring.yaml 结构化参数
const scoringForm = reactive({
  weightPbPct: 40,
  weightPePct: 40,
  weightLowPct: 20,
  minTotalScore: 70,
  pbAnchorDefault: 1.0,
  peAnchorDefault: 8.0,
  pbTiers: [] as ScoringTierItem[],
  pbElseScore: 25,
  peTiers: [] as ScoringTierItem[],
  peElseScore: 25,
  distBuckets: [] as ScoringBucketItem[],
  distElseScore: 25,
  treatMissingAsPass: true,
  debtRatioCondition: 'below_industry_median',
  goodwillMaxPct: 30,
  pledgeMaxPct: 30,
  excludeSt: true,
  minPrice: 0,
  minMarketCap: 0,
  majorKeywords: [] as string[],
})

const pbAnchorMap = reactive(new Map<string, number>())
const peAnchorMap = reactive(new Map<string, number>())

// 初始快照，用于精确计算 Dirty 状态与重置
const initialSnapshots = reactive({
  global: '',
  weights: '',
  risk: '',
  anchors: '',
  pbAnchorValues: new Map<string, number>(),
  peAnchorValues: new Map<string, number>(),
})

// UI 局部状态
const anchorMode = ref<'pb' | 'pe'>('pb')
const anchorFilter = ref<'all' | 'custom' | 'default'>('all')
const selectedL1 = ref('')
const anchorSearch = ref('')

// ── 校验与衍生计算 ──
const positionInvalid = computed(() => globalForm.pbBottom >= globalForm.pbAverage)

const calcTargetPosition = (pb: number): number => {
  if (positionInvalid.value) return 0
  const maxPos = globalForm.maxPositionPct / 100
  if (pb >= globalForm.pbAverage) return 0
  if (pb <= globalForm.pbBottom) return maxPos
  return ((globalForm.pbAverage - pb) / (globalForm.pbAverage - globalForm.pbBottom)) * maxPos
}

const liveTargetPosition = computed(() => {
  if (marketPb.value === null || positionInvalid.value) return null
  return calcTargetPosition(marketPb.value)
})

const positionLadder = computed(() => {
  const b = globalForm.pbBottom
  const a = globalForm.pbAverage
  const step = (a - b) / 4
  const points: Array<{ pb: number; isCurrent: boolean }> = positionInvalid.value
    ? [{ pb: 1.0, isCurrent: false }, { pb: 1.5, isCurrent: false }, { pb: 2.0, isCurrent: false }]
    : [0, 1, 2, 3, 4].map(i => ({ pb: Number((b + step * i).toFixed(2)), isCurrent: false }))

  if (marketPb.value !== null && !positionInvalid.value) {
    const cur = Number(marketPb.value.toFixed(2))
    const exists = points.find(p => Math.abs(p.pb - cur) < 0.03)
    if (exists) {
      exists.isCurrent = true
    } else {
      points.push({ pb: cur, isCurrent: true })
      points.sort((x, y) => x.pb - y.pb)
    }
  }
  return points.map(p => ({
    label: `PB ${p.pb.toFixed(2)}`,
    pct: calcTargetPosition(p.pb) * 100,
    isCurrent: p.isCurrent,
  }))
})

const weightSumPct = computed(
  () => Number(scoringForm.weightPbPct || 0) + Number(scoringForm.weightPePct || 0) + Number(scoringForm.weightLowPct || 0),
)
const weightValid = computed(() => Math.abs(weightSumPct.value - 100) < 0.01)

const normalizeWeights = () => {
  const total = weightSumPct.value
  if (total <= 0) return
  const pb = Math.round((scoringForm.weightPbPct / total) * 100)
  const pe = Math.round((scoringForm.weightPePct / total) * 100)
  scoringForm.weightPbPct = pb
  scoringForm.weightPePct = pe
  scoringForm.weightLowPct = Math.max(0, 100 - pb - pe)
}

// ── 行业双锚点辅助 ──
const isFirstOccurrence = (anchorKey: string, l2: string) => firstOccurrenceL2.get(anchorKey) === l2

const activeAnchorMap = computed(() => (anchorMode.value === 'pb' ? pbAnchorMap : peAnchorMap))
const activeAnchorDefault = computed(() =>
  anchorMode.value === 'pb' ? scoringForm.pbAnchorDefault : scoringForm.peAnchorDefault,
)

const currentAnchorVal = (anchorKey: string) =>
  activeAnchorMap.value.get(anchorKey) ?? activeAnchorDefault.value

const setAnchorVal = (anchorKey: string, val: number | undefined) => {
  if (typeof val !== 'number' || Number.isNaN(val) || val < 0) return
  activeAnchorMap.value.set(anchorKey, val)
}

const onAnchorInput = (anchorKey: string, event: Event) => {
  const raw = (event.target as HTMLInputElement)?.value
  if (raw === '' || raw === undefined) return
  const num = parseFloat(raw)
  if (Number.isFinite(num) && num >= 0) {
    setAnchorVal(anchorKey, num)
  }
}

const resetAnchorToDefault = (anchorKey: string) => {
  activeAnchorMap.value.delete(anchorKey)
}

const isUsingDefault = (anchorKey: string) => !activeAnchorMap.value.has(anchorKey)

const isAnchorModified = (anchorKey: string) => {
  const origMap = anchorMode.value === 'pb' ? initialSnapshots.pbAnchorValues : initialSnapshots.peAnchorValues
  const hadOrig = origMap.has(anchorKey)
  const hasCur = activeAnchorMap.value.has(anchorKey)
  if (hadOrig !== hasCur) return true
  if (!hasCur) return false
  return Math.abs((activeAnchorMap.value.get(anchorKey) ?? 0) - (origMap.get(anchorKey) ?? 0)) > 1e-6
}

const totalL2Count = computed(() =>
  industryGroups.value.reduce((sum, g) => sum + g.children.length, 0),
)

const customPbCount = computed(() => pbAnchorMap.size)

const customPeCount = computed(() => peAnchorMap.size)

const l1Options = computed(() => industryGroups.value.map(g => g.l1))

const groupCustomCount = (group: IndustryAnchorGroup) =>
  group.children.filter(c => !isUsingDefault(c.anchor_key)).length

const filteredAnchorGroups = computed<IndustryAnchorGroup[]>(() => {
  const kw = anchorSearch.value.trim().toLowerCase()
  return industryGroups.value
    .filter(g => !selectedL1.value || g.l1 === selectedL1.value)
    .map(g => ({
      l1: g.l1,
      children: g.children.filter(c => {
        if (anchorFilter.value === 'custom' && isUsingDefault(c.anchor_key)) return false
        if (anchorFilter.value === 'default' && !isUsingDefault(c.anchor_key)) return false
        if (!kw) return true
        return (
          (c.l2 || '').toLowerCase().includes(kw) ||
          (g.l1 || '').toLowerCase().includes(kw) ||
          (c.anchor_key || '').toLowerCase().includes(kw)
        )
      }),
    }))
    .filter(g => g.children.length > 0)
    // 按二级行业数量从多到少排序，配合多列瀑布流让版面更整齐紧凑
    .sort((a, b) => b.children.length - a.children.length || a.l1.localeCompare(b.l1, 'zh-CN'))
})

// ── 变更追踪 ──
const serializeGlobal = () =>
  JSON.stringify({
    pbBottom: Number(globalForm.pbBottom.toFixed(4)),
    pbAverage: Number(globalForm.pbAverage.toFixed(4)),
    maxPositionPct: Number(globalForm.maxPositionPct),
  })

const serializeWeights = () =>
  JSON.stringify({
    w: [scoringForm.weightPbPct, scoringForm.weightPePct, scoringForm.weightLowPct],
    min: scoringForm.minTotalScore,
    pbTiers: scoringForm.pbTiers,
    pbElse: scoringForm.pbElseScore,
    peTiers: scoringForm.peTiers,
    peElse: scoringForm.peElseScore,
    dist: scoringForm.distBuckets,
    distElse: scoringForm.distElseScore,
  })

const serializeRisk = () =>
  JSON.stringify({
    missing: scoringForm.treatMissingAsPass,
    debt: scoringForm.debtRatioCondition,
    gw: scoringForm.goodwillMaxPct,
    pl: scoringForm.pledgeMaxPct,
    st: scoringForm.excludeSt,
    price: scoringForm.minPrice,
    cap: scoringForm.minMarketCap,
    kw: scoringForm.majorKeywords,
  })

const serializeAnchors = () => {
  const pbEntries = Array.from(pbAnchorMap.entries()).sort(([a], [b]) => a.localeCompare(b))
  const peEntries = Array.from(peAnchorMap.entries()).sort(([a], [b]) => a.localeCompare(b))
  return JSON.stringify({
    pbDef: scoringForm.pbAnchorDefault,
    peDef: scoringForm.peAnchorDefault,
    pbEntries,
    peEntries,
  })
}

const globalDirty = computed(() => Boolean(initialSnapshots.global) && serializeGlobal() !== initialSnapshots.global)
const weightsDirty = computed(() => Boolean(initialSnapshots.weights) && serializeWeights() !== initialSnapshots.weights)
const riskDirty = computed(() => Boolean(initialSnapshots.risk) && serializeRisk() !== initialSnapshots.risk)
const anchorsDirty = computed(() => Boolean(initialSnapshots.anchors) && serializeAnchors() !== initialSnapshots.anchors)

const scoringDirty = computed(() => weightsDirty.value || riskDirty.value || anchorsDirty.value)
const changeSections = computed(() => {
  const list: string[] = []
  if (globalDirty.value) list.push('仓位基准')
  if (weightsDirty.value) list.push('权重与分档')
  if (riskDirty.value) list.push('股票排雷')
  if (anchorsDirty.value) list.push('行业锚点')
  return list
})
const hasChanges = computed(() => changeSections.value.length > 0)

const captureSnapshots = () => {
  initialSnapshots.global = serializeGlobal()
  initialSnapshots.weights = serializeWeights()
  initialSnapshots.risk = serializeRisk()
  initialSnapshots.anchors = serializeAnchors()
  initialSnapshots.pbAnchorValues = new Map(pbAnchorMap)
  initialSnapshots.peAnchorValues = new Map(peAnchorMap)
}

// ── 加载与保存 ──
const load = async () => {
  loading.value = true
  try {
    const [settingsRes, scoringRes, marketRes, fxRes] = await Promise.allSettled([
      settingsService.getAll(),
      settingsService.getScoringConfig(),
      api.get('/api/market/current', { silentErrorToast: true } as any),
      settingsService.getFxRatesStatus(),
    ])

    if (settingsRes.status === 'fulfilled' && settingsRes.value.data?.status === 'success') {
      const d = settingsRes.value.data.data || {}
      globalForm.pbBottom = parseFloat(d.pb_bottom?.value || '1.0')
      globalForm.pbAverage = parseFloat(d.pb_average?.value || '2.5')
      globalForm.maxPositionPct = Math.round(parseFloat(d.max_position?.value || '0.95') * 100)
    }
    if (fxRes.status === 'fulfilled' && fxRes.value.data?.status === 'success') {
      fxStatus.value = fxRes.value.data.data
    }

    if (scoringRes.status === 'fulfilled' && scoringRes.value.data?.status === 'success') {
      const s = scoringRes.value.data.data
      scoringForm.weightPbPct = Math.round((s.weights?.pb ?? 0.4) * 100)
      scoringForm.weightPePct = Math.round((s.weights?.pe_ttm ?? 0.4) * 100)
      scoringForm.weightLowPct = Math.round((s.weights?.distance_from_1y_low ?? 0.2) * 100)
      scoringForm.minTotalScore = s.min_total_score ?? 70

      scoringForm.pbAnchorDefault = s.pb?.anchor_default ?? 1.0
      scoringForm.pbTiers = (s.pb?.tiers || []).map(t => ({ ...t }))
      scoringForm.pbElseScore = s.pb?.else_score ?? 25

      scoringForm.peAnchorDefault = s.pe_ttm?.anchor_default ?? 8.0
      scoringForm.peTiers = (s.pe_ttm?.tiers || []).map(t => ({ ...t }))
      scoringForm.peElseScore = s.pe_ttm?.else_score ?? 25

      scoringForm.distBuckets = (s.distance_from_1y_low?.buckets || []).map(b => ({ ...b }))
      scoringForm.distElseScore = s.distance_from_1y_low?.else_score ?? 25

      scoringForm.treatMissingAsPass = Boolean(s.negatives?.treat_missing_as_pass ?? true)
      scoringForm.debtRatioCondition = s.negatives?.debt_ratio_condition || 'below_industry_median'
      scoringForm.goodwillMaxPct = s.negatives?.goodwill_max_pct ?? 30
      scoringForm.pledgeMaxPct = s.negatives?.pledge_max_pct ?? 30

      scoringForm.excludeSt = Boolean(s.exclusions?.exclude_if_st_in_name ?? true)
      scoringForm.minPrice = s.exclusions?.min_price ?? 0
      scoringForm.minMarketCap = s.exclusions?.min_market_cap ?? 0
      scoringForm.majorKeywords = [...(s.major_events_keywords || [])]

      industryWarning.value = s.industry_warning || ''
      industryGroups.value = s.industries || []
      configHash.value = s.config_hash

      // 仅将显式覆盖（explicit）写入 Map；使用默认值的行业不写入 Map，动态引用当前默认值
      pbAnchorMap.clear()
      peAnchorMap.clear()
      firstOccurrenceL2.clear()
      const knownKeys = new Set<string>()
      for (const g of industryGroups.value) {
        for (const c of g.children) {
          knownKeys.add(c.anchor_key)
          if (!firstOccurrenceL2.has(c.anchor_key)) {
            firstOccurrenceL2.set(c.anchor_key, c.l2)
            if (c.pb_source === 'explicit') pbAnchorMap.set(c.anchor_key, c.pb_anchor)
            if (c.pe_source === 'explicit') peAnchorMap.set(c.anchor_key, c.pe_anchor)
          }
        }
      }

      // 保留不在当前行业清单中的历史锚点 key，避免保存时丢失
      const pbOrphans: Record<string, number> = {}
      Object.entries(s.pb?.anchors_by_industry || {}).forEach(([k, v]) => {
        if (!knownKeys.has(k)) pbOrphans[k] = v
      })
      orphanPbAnchors.value = pbOrphans

      const peOrphans: Record<string, number> = {}
      Object.entries(s.pe_ttm?.anchors_by_industry || {}).forEach(([k, v]) => {
        if (!knownKeys.has(k)) peOrphans[k] = v
      })
      orphanPeAnchors.value = peOrphans
    } else if (scoringRes.status === 'rejected') {
      ElMessage.error('加载打分规则配置失败: ' + userMessage(scoringRes.reason, '请稍后重试'))
    }

    if (marketRes.status === 'fulfilled') {
      const pbVal = Number(marketRes.value.data?.data?.pb ?? marketRes.value.data?.pb)
      marketPb.value = Number.isFinite(pbVal) && pbVal > 0 ? pbVal : null
    }

    captureSnapshots()
  } finally {
    loading.value = false
  }
}

const buildScoringPayload = (): ScoringConfigUpdatePayload => {
  const pbAnchors: Record<string, number> = { ...orphanPbAnchors.value }
  pbAnchorMap.forEach((val, key) => {
    pbAnchors[key] = val
  })

  const peAnchors: Record<string, number> = { ...orphanPeAnchors.value }
  peAnchorMap.forEach((val, key) => {
    peAnchors[key] = val
  })

  return {
    expected_hash: configHash.value,
    weights: {
      pb: Number((scoringForm.weightPbPct / 100).toFixed(4)),
      pe_ttm: Number((scoringForm.weightPePct / 100).toFixed(4)),
      distance_from_1y_low: Number((scoringForm.weightLowPct / 100).toFixed(4)),
    },
    min_total_score: scoringForm.minTotalScore,
    pb: {
      anchor_default: scoringForm.pbAnchorDefault,
      tiers: scoringForm.pbTiers.map(t => ({ delta: t.delta, score: t.score })),
      else_score: scoringForm.pbElseScore,
      anchors_by_industry: pbAnchors,
    },
    pe_ttm: {
      anchor_default: scoringForm.peAnchorDefault,
      tiers: scoringForm.peTiers.map(t => ({ delta: t.delta, score: t.score })),
      else_score: scoringForm.peElseScore,
      anchors_by_industry: peAnchors,
    },
    distance_from_1y_low: {
      buckets: scoringForm.distBuckets.map(b => ({ max: b.max, score: b.score })),
      else_score: scoringForm.distElseScore,
    },
    negatives: {
      treat_missing_as_pass: scoringForm.treatMissingAsPass,
      debt_ratio_condition: scoringForm.debtRatioCondition,
      goodwill_max_pct: scoringForm.goodwillMaxPct,
      pledge_max_pct: scoringForm.pledgeMaxPct,
    },
    exclusions: {
      exclude_if_st_in_name: scoringForm.excludeSt,
      min_price: scoringForm.minPrice,
      min_market_cap: scoringForm.minMarketCap,
    },
    major_events_keywords: [...scoringForm.majorKeywords],
  }
}

const save = async (): Promise<boolean> => {
  if (positionInvalid.value) {
    ElMessage.warning('PB 底部必须小于市场平均 PB，请修正后再保存')
    return false
  }
  if (!weightValid.value) {
    ElMessage.warning(`三项打分权重之和必须等于 100%（当前 ${weightSumPct.value.toFixed(0)}%）`)
    return false
  }

  saving.value = true
  try {
    const tasks: Promise<any>[] = []
    const saveGlobal = globalDirty.value || !scoringDirty.value
    if (saveGlobal) {
      tasks.push(
        settingsService.updateAll({
          pb_bottom: globalForm.pbBottom.toString(),
          pb_average: globalForm.pbAverage.toString(),
          max_position: (globalForm.maxPositionPct / 100).toString(),
        }),
      )
    }
    if (scoringDirty.value) {
      tasks.push(
        settingsService.updateScoringConfig(buildScoringPayload()).then(res => {
          const nextHash = (res.data as any)?.config_hash
          if (nextHash) configHash.value = nextHash
        }),
      )
    }
    await Promise.all(tasks)
    captureSnapshots()
    ElMessage.success('策略参数已保存')
    return true
  } catch (e: any) {
    ElMessage.error('保存失败: ' + userMessage(e, '请检查参数后重试'))
    return false
  } finally {
    saving.value = false
  }
}

const reset = async () => {
  await load()
  ElMessage.info('已还原为上次保存的参数')
}

const goStrategyConfig = () => {
  router.push('/strategy/config')
}

onMounted(load)

defineExpose({
  save,
  reset,
  load,
  hasChanges,
  changeCount: computed(() => changeSections.value.length),
  saving,
  loading,
})
</script>

<style scoped>
.spw-root {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.mono {
  font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace;
  font-variant-numeric: tabular-nums;
}

/* ── Intro Bar ── */
.spw-intro-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  flex-wrap: wrap;
}
.spw-intro-text {
  margin: 0;
  font-size: 12.5px;
  color: var(--text-muted);
}
.spw-intro-text strong {
  color: var(--text-secondary);
  font-weight: 600;
}
.spw-link-btn {
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.04);
  color: var(--primary-color);
  border-radius: 8px;
  padding: 4px 10px;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
  font-family: inherit;
  transition: background 0.15s ease;
}
.spw-link-btn:hover {
  background: rgba(10, 132, 255, 0.12);
}

/* ── KPI Cards（统一全站 .dcs-kpi-card / .dcs-panel） ── */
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
  min-width: 0;
}
.dcs-kpi-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.dcs-kpi-label {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-secondary);
}
.dcs-pill {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  white-space: nowrap;
}
.pill-info { color: var(--primary-color); background: rgba(10, 132, 255, 0.12); }
.pill-neutral { color: var(--text-secondary); background: rgba(128, 128, 128, 0.12); }
.pill-pos { color: var(--danger-color, #ff453a); background: rgba(255, 69, 58, 0.12); }
.pill-neg { color: var(--success-color, #30d158); background: rgba(48, 209, 88, 0.12); }
.pill-warn { color: #f59e0b; background: rgba(245, 158, 11, 0.14); }

.dcs-kpi-primary {
  font-size: 20px;
  font-weight: 700;
  color: var(--text-color);
  letter-spacing: -0.02em;
  display: flex;
  align-items: baseline;
  gap: 8px;
  flex-wrap: wrap;
}
.dcs-kpi-primary small {
  font-size: 12px;
  font-weight: 500;
  color: var(--text-secondary);
}
.dcs-kpi-meta {
  font-size: 12px;
  color: var(--text-secondary);
}
.dcs-kpi-meta strong { color: var(--text-color); font-weight: 600; }
.dcs-kpi-foot {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.5;
  color: var(--text-muted);
}

/* ── Weight Bar ── */
.spw-weight-bar {
  display: flex;
  height: 7px;
  border-radius: 999px;
  overflow: hidden;
  background: rgba(128, 128, 128, 0.15);
  gap: 2px;
}
.wb-seg { height: 100%; transition: width 0.2s ease; }
.wb-pb { background: #3b82f6; }
.wb-pe { background: #10b981; }
.wb-low { background: #f59e0b; }

/* ── Panel ── */
.dcs-panel {
  background: var(--card-bg);
  border: 1px solid var(--border-color);
  border-radius: 12px;
  box-shadow: var(--glass-shadow);
  padding: 16px 18px;
  display: flex;
  flex-direction: column;
  gap: 14px;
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
.dcs-panel-title {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--text-color);
}
.dcs-panel-sub {
  font-size: 11.5px;
  color: var(--text-muted);
}
.spw-head-left, .spw-head-right {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.spw-dirty-dot {
  font-size: 11px;
  font-weight: 600;
  color: #f59e0b;
  background: rgba(245, 158, 11, 0.14);
  padding: 1px 7px;
  border-radius: 999px;
}

/* ── Two-column Layout ── */
.spw-two-col {
  display: grid;
  grid-template-columns: minmax(0, 1.15fr) minmax(0, 0.85fr);
  gap: 18px;
  align-items: start;
}
.spw-form-col {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.spw-field {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 14px;
  flex-wrap: wrap;
}
.spw-field--slider {
  flex-direction: column;
  align-items: stretch;
  gap: 6px;
}
.spw-field-label {
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 13px;
  font-weight: 500;
  color: var(--text-color);
}
.spw-field-hint {
  font-size: 11.5px;
  font-weight: 400;
  color: var(--text-muted);
}
.spw-slider-row {
  display: flex;
  align-items: center;
  gap: 12px;
}
.spw-slider-val {
  min-width: 42px;
  text-align: right;
  font-size: 13px;
  font-weight: 600;
  color: var(--primary-color);
}
.spw-divider {
  height: 1px;
  background: var(--border-color);
  margin: 2px 0;
}
.spw-inline-error {
  font-size: 12px;
  color: var(--danger-color, #ff453a);
  background: rgba(255, 69, 58, 0.1);
  border: 1px solid rgba(255, 69, 58, 0.25);
  border-radius: 8px;
  padding: 7px 10px;
}

/* ── Ladder Preview ── */
.spw-preview-box {
  background: rgba(255, 255, 255, 0.025);
  border: 1px solid var(--border-color);
  border-radius: 10px;
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
[data-theme="light"] .spw-preview-box {
  background: rgba(15, 23, 42, 0.025);
}
.spw-preview-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.spw-preview-title { font-size: 12.5px; font-weight: 600; color: var(--text-color); }
.spw-preview-sub { font-size: 11px; color: var(--text-muted); }
.spw-ladder { display: flex; flex-direction: column; gap: 9px; }
.spw-ladder-row {
  display: grid;
  grid-template-columns: 98px 1fr 48px;
  align-items: center;
  gap: 10px;
  font-size: 12px;
  padding: 4px 6px;
  border-radius: 6px;
}
.spw-ladder-row.is-current {
  background: rgba(10, 132, 255, 0.10);
  font-weight: 600;
}
.spw-ladder-pb { color: var(--text-secondary); display: flex; align-items: center; gap: 4px; }
.spw-cur-badge {
  font-style: normal;
  font-size: 10px;
  padding: 0 5px;
  border-radius: 4px;
  background: var(--primary-color);
  color: #fff;
}
.spw-ladder-track {
  height: 7px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.16);
  overflow: hidden;
}
.spw-ladder-fill {
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, #3b82f6, #10b981);
  transition: width 0.2s ease;
}
.spw-ladder-pct { text-align: right; color: var(--text-color); font-weight: 600; }

/* ── Weights Grid ── */
.spw-weights-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 12px;
}
.spw-weight-card {
  padding: 12px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.02);
  display: flex;
  flex-direction: column;
  gap: 4px;
}
[data-theme="light"] .spw-weight-card {
  background: rgba(15, 23, 42, 0.02);
}
.spw-wc-top {
  display: flex;
  align-items: center;
  gap: 8px;
}
.spw-wc-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}
.spw-wc-name { font-size: 12.5px; font-weight: 600; color: var(--text-color); flex: 1; }
.spw-wc-val { font-size: 14px; font-weight: 700; color: var(--text-color); }

.spw-threshold-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-top: 10px;
  border-top: 1px dashed var(--border-color);
  flex-wrap: wrap;
}
.spw-inline-ctrl {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.spw-unit { font-size: 12px; color: var(--text-muted); }

/* ── Fold / Tiers ── */
.spw-fold-wrap {
  border-top: 1px solid var(--border-color);
  padding-top: 10px;
}
.spw-fold-toggle {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  background: transparent;
  border: 0;
  color: var(--text-secondary);
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
  padding: 4px 0;
  font-family: inherit;
}
.spw-fold-toggle:hover { color: var(--text-color); }
.spw-fold-arrow { font-size: 11px; color: var(--text-muted); }
.spw-fold-body {
  margin-top: 12px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.spw-seg-bar {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 9px;
  background: rgba(255, 255, 255, 0.05);
  border: 1px solid var(--border-color);
  width: fit-content;
}
[data-theme="light"] .spw-seg-bar { background: rgba(15, 23, 42, 0.045); }
.spw-seg-btn {
  border: 0;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  font-weight: 500;
  padding: 4px 11px;
  border-radius: 6px;
  cursor: pointer;
  font-family: inherit;
  transition: all 0.15s ease;
}
.spw-seg-btn.active {
  background: rgba(255, 255, 255, 0.12);
  color: var(--text-color);
  font-weight: 600;
}
[data-theme="light"] .spw-seg-btn.active {
  background: #fff;
  color: #0f172a;
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
}

.spw-tier-editor { display: flex; flex-direction: column; gap: 10px; align-items: flex-start; }
.spw-tier-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
  border: 1px solid var(--border-color);
  border-radius: 8px;
  overflow: hidden;
}
.spw-tier-table th {
  text-align: left;
  padding: 8px 10px;
  font-size: 11.5px;
  color: var(--text-muted);
  background: rgba(255, 255, 255, 0.03);
  border-bottom: 1px solid var(--border-color);
}
.spw-tier-table td {
  padding: 7px 10px;
  border-bottom: 1px solid var(--border-color);
  vertical-align: middle;
}
.spw-tier-table tr:last-child td { border-bottom: 0; }
.spw-tier-explain { font-size: 12px; color: var(--text-secondary); }
.spw-else-row { background: rgba(128, 128, 128, 0.04); }

.spw-mini-btn {
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.05);
  color: var(--text-color);
  border-radius: 7px;
  padding: 4px 10px;
  font-size: 12px;
  cursor: pointer;
  font-family: inherit;
}
.spw-mini-btn:hover { background: rgba(255, 255, 255, 0.1); }
.spw-danger-link {
  border: 0;
  background: transparent;
  color: var(--danger-color, #ff453a);
  font-size: 12px;
  cursor: pointer;
  font-family: inherit;
}
.spw-danger-link:disabled { opacity: 0.35; cursor: not-allowed; }

/* ── Risk Subcards & Keywords ── */
.spw-subcard {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 14px 16px;
  border-radius: 10px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.02);
}
[data-theme="light"] .spw-subcard { background: rgba(15, 23, 42, 0.02); }
.spw-subcard-title {
  font-size: 12.5px;
  font-weight: 600;
  color: var(--text-secondary);
  padding-bottom: 8px;
  border-bottom: 1px solid var(--border-color);
}
.spw-kw-block { padding-top: 4px; }
.spw-kw-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
.spw-kw-tag {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 9px;
  border-radius: 999px;
  font-size: 12px;
  background: rgba(255, 69, 58, 0.10);
  color: var(--danger-color, #ff453a);
  border: 1px solid rgba(255, 69, 58, 0.22);
}
.spw-kw-remove {
  border: 0;
  background: transparent;
  color: inherit;
  font-size: 13px;
  line-height: 1;
  cursor: pointer;
  padding: 0;
}
.spw-kw-add {
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.spw-kw-input {
  height: 26px;
  padding: 0 9px;
  border-radius: 999px;
  border: 1px dashed var(--border-color);
  background: transparent;
  color: var(--text-color);
  font-size: 12px;
  width: 145px;
  outline: none;
  font-family: inherit;
}
.spw-kw-input:focus {
  border-color: var(--primary-color);
}

/* ── Anchor Multi-Column Cards（三栏紧凑卡片，纯数字直填无加减号） ── */
.spw-default-anchor-ctrl {
  display: flex;
  align-items: center;
  gap: 8px;
}
.spw-warning-banner {
  padding: 9px 12px;
  border-radius: 8px;
  background: rgba(245, 158, 11, 0.12);
  border: 1px solid rgba(245, 158, 11, 0.3);
  color: #f59e0b;
  font-size: 12.5px;
}
.spw-anchor-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  flex-wrap: wrap;
}
.spw-anchor-filters {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.spw-anchor-masonry {
  column-count: 3;
  column-gap: 12px;
}
.spw-l1-card {
  display: inline-block;
  width: 100%;
  margin-bottom: 12px;
  break-inside: avoid;
  page-break-inside: avoid;
  border: 1px solid var(--border-color);
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.02);
  overflow: hidden;
  min-width: 0;
}
.spw-l1-custom {
  color: var(--primary-color);
  font-weight: 700;
}
[data-theme="light"] .spw-l1-card {
  background: rgba(15, 23, 42, 0.018);
}
.spw-l1-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 12px;
  background: rgba(255, 255, 255, 0.035);
  border-bottom: 1px solid var(--border-color);
}
[data-theme="light"] .spw-l1-head {
  background: rgba(15, 23, 42, 0.035);
}
.spw-l1-name {
  font-size: 12.5px;
  font-weight: 700;
  color: var(--text-color);
}
.spw-l1-count {
  font-size: 11px;
  color: var(--text-muted);
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(128, 128, 128, 0.12);
}
.spw-l2-list {
  display: flex;
  flex-direction: column;
}
.spw-l2-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 10px 5px 12px;
  border-bottom: 1px solid var(--border-color);
  transition: background 0.12s ease;
}
.spw-l2-row:last-child {
  border-bottom: 0;
}
.spw-l2-row:hover {
  background: rgba(255, 255, 255, 0.03);
}
.spw-l2-row.is-modified {
  box-shadow: inset 3px 0 0 var(--primary-color);
  background: rgba(10, 132, 255, 0.06);
}
.spw-l2-row.is-default .spw-l2-name {
  color: var(--text-secondary);
}
.spw-l2-label {
  display: flex;
  align-items: baseline;
  gap: 4px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12.5px;
  color: var(--text-color);
}
.spw-l2-name {
  overflow: hidden;
  text-overflow: ellipsis;
}
.alias-hint {
  font-size: 10.5px;
  color: var(--text-muted);
  flex-shrink: 0;
}
.spw-l2-ctrl {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}
.spw-num-input {
  width: 62px;
  height: 25px;
  padding: 0 7px;
  border-radius: 6px;
  border: 1px solid var(--border-color);
  background: rgba(255, 255, 255, 0.04);
  color: var(--text-secondary);
  font-size: 12.5px;
  text-align: right;
  outline: none;
  transition: border-color 0.15s ease, background 0.15s ease, color 0.15s ease;
  -moz-appearance: textfield;
}
.spw-num-input::-webkit-outer-spin-button,
.spw-num-input::-webkit-inner-spin-button {
  -webkit-appearance: none;
  margin: 0;
}
[data-theme="light"] .spw-num-input {
  background: #ffffff;
}
.spw-num-input:focus {
  border-color: var(--primary-color);
  color: var(--text-color);
}
.spw-num-input.is-custom {
  border-color: rgba(10, 132, 255, 0.45);
  background: rgba(10, 132, 255, 0.10);
  color: var(--text-color);
  font-weight: 600;
}
.spw-num-input--head {
  width: 72px;
  height: 28px;
  font-weight: 600;
  color: var(--text-color);
}
.spw-reset-icon {
  width: 20px;
  height: 20px;
  padding: 0;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: var(--text-muted);
  font-size: 12px;
  line-height: 1;
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.spw-reset-icon:hover {
  background: rgba(255, 255, 255, 0.08);
  color: var(--text-color);
}
.shared-value { font-size: 12.5px; color: var(--text-secondary); }
.shared-hint { font-size: 10.5px; color: var(--text-muted); }
.spw-empty-hint {
  text-align: center;
  padding: 24px 0;
  font-size: 12.5px;
  color: var(--text-muted);
}

@media (max-width: 1280px) {
  .spw-anchor-masonry {
    column-count: 2;
  }
}

@media (max-width: 960px) {
  .dcs-grid-3,
  .spw-two-col,
  .spw-weights-grid {
    grid-template-columns: 1fr;
  }
  .spw-anchor-masonry {
    column-count: 1;
  }
}
</style>
