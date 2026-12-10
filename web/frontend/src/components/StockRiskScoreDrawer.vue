<template>
  <el-drawer
    :model-value="visible"
    :title="stock ? stock.name : '评分与风险详情'"
    size="480px"
    destroy-on-close
    @close="onClose"
  >
    <template v-if="stock">
      <!-- 顶部身份与快捷操作 -->
      <div class="detail-top">
        <div class="detail-meta">
          <span class="detail-code">{{ stock.ts_code }}</span>
          <span class="detail-ind">
            {{ stock.industry_l1 || stock.tdx_l1 || '—' }}
            <template v-if="stock.industry && stock.industry !== (stock.industry_l1 || stock.tdx_l1)">
              &nbsp;/&nbsp;{{ stock.industry }}
            </template>
          </span>
        </div>
        <div class="detail-actions">
          <el-button size="small" @click="copyCode(stock.ts_code)">复制代码</el-button>
          <el-button size="small" type="primary" @click="openF10(stock.ts_code)">同花顺 F10</el-button>
        </div>
      </div>

      <!-- 双评分摘要条 -->
      <div class="detail-summary">
        <div class="summary-item">
          <div class="summary-value" :style="{ color: stock.score != null ? getScoreColor(stock.score) : 'var(--text-muted)' }">
            {{ stock.score != null ? `${stock.score}%` : '—' }}
          </div>
          <div class="summary-label">评分（1年低点）</div>
        </div>
        <div class="summary-divider"></div>
        <div class="summary-item">
          <div class="summary-value" :style="{ color: stock.score_3y != null ? getScoreColor(stock.score_3y) : 'var(--text-muted)' }">
            {{ stock.score_3y != null ? `${stock.score_3y}%` : '—' }}
          </div>
          <div class="summary-label">评分（3年低点）</div>
        </div>
        <div class="summary-divider"></div>
        <div class="summary-item">
          <span v-if="stock.risk_level" class="risk-pill" :class="`risk-${stock.risk_level}`">
            {{ stock.risk_level === 'low' ? '低风险' : stock.risk_level === 'medium' ? '中风险' : '高风险' }}
          </span>
          <span v-else class="val-muted" style="font-size: 12px">未评估</span>
          <div class="summary-label" style="margin-top: 4px">风险等级</div>
        </div>
      </div>

      <!-- 价格与低点信息 -->
      <div class="price-row" v-if="displayPrice != null">
        <div class="pr-item">
          <div class="pr-val">{{ displayPrice.toFixed(2) }}</div>
          <div class="pr-label">最新价</div>
        </div>
        <div class="pr-item" v-if="stock.rise_from_1y_low_pct != null">
          <div class="pr-val" :class="stock.rise_from_1y_low_pct > 0 ? 'chg-up' : 'chg-dn'">
            {{ stock.rise_from_1y_low_pct > 0 ? '+' : '' }}{{ Number(stock.rise_from_1y_low_pct).toFixed(1) }}%
          </div>
          <div class="pr-label">距1年低<template v-if="stock.low_252d != null"> ¥{{ Number(stock.low_252d).toFixed(2) }}</template></div>
        </div>
        <div class="pr-item" v-if="stock.rise_from_all_low_pct != null">
          <div class="pr-val" :class="stock.rise_from_all_low_pct > 0 ? 'chg-up' : 'chg-dn'">
            {{ stock.rise_from_all_low_pct > 0 ? '+' : '' }}{{ Number(stock.rise_from_all_low_pct).toFixed(1) }}%
          </div>
          <div class="pr-label">距历史低<template v-if="stock.low_all != null"> ¥{{ Number(stock.low_all).toFixed(2) }}</template></div>
        </div>
      </div>

      <!-- 四项评分计算细则卡 -->
      <div class="score-cards">
        <div class="score-card">
          <div class="sc-header">
            <span class="sc-label">PB 评分（40%）</span>
            <span class="sc-value" :style="{ color: getSubScoreColor(stock.pb_score) }">{{ stock.pb_score ?? '—' }}</span>
          </div>
          <el-progress
            v-if="stock.pb_score != null"
            :percentage="stock.pb_score"
            :color="getSubScoreColor(stock.pb_score)"
            :show-text="false"
            :stroke-width="5"
          />
          <div class="sc-detail">
            当前 PB <strong>{{ stock.pb != null ? Number(stock.pb).toFixed(2) : '—' }}</strong>
            &nbsp;·&nbsp;锚点 PB <strong>{{ stock.anchor_pb != null ? Number(stock.anchor_pb).toFixed(2) : '—' }}</strong>
          </div>
        </div>

        <div class="score-card">
          <div class="sc-header">
            <span class="sc-label">PE 评分（40%）</span>
            <span class="sc-value" :style="{ color: getSubScoreColor(stock.pe_score) }">{{ stock.pe_score ?? '—' }}</span>
          </div>
          <el-progress
            v-if="stock.pe_score != null"
            :percentage="stock.pe_score"
            :color="getSubScoreColor(stock.pe_score)"
            :show-text="false"
            :stroke-width="5"
          />
          <div class="sc-detail">
            <template v-if="stock.pe_is_loss">
              当前 PE(TTM) <strong class="val-danger">{{ peValue != null ? `${peValue.toFixed(2)}（亏损，计 0 分）` : '亏损（计 0 分）' }}</strong>
            </template>
            <template v-else>
              当前 PE(TTM) <strong>{{ peValue != null ? peValue.toFixed(2) : '—' }}</strong>
            </template>
            <template v-if="stock.anchor_pe != null">
              &nbsp;·&nbsp;锚点 PE <strong>{{ stock.anchor_pe }}</strong>
            </template>
          </div>
        </div>

        <div class="score-card">
          <div class="sc-header">
            <span class="sc-label">距低点评分 · 1年（20%）</span>
            <span class="sc-value" :style="{ color: getSubScoreColor(stock.dist_score) }">{{ stock.dist_score ?? '—' }}</span>
          </div>
          <el-progress
            v-if="stock.dist_score != null"
            :percentage="stock.dist_score"
            :color="getSubScoreColor(stock.dist_score)"
            :show-text="false"
            :stroke-width="5"
          />
          <div class="sc-detail">
            距1年低点
            <span
              v-if="stock.rise_from_1y_low_pct != null"
              :class="stock.rise_from_1y_low_pct > 0 ? 'chg-up' : 'chg-dn'"
            >
              {{ stock.rise_from_1y_low_pct > 0 ? '+' : '' }}{{ Number(stock.rise_from_1y_low_pct).toFixed(1) }}%
            </span>
            <span v-if="stock.low_252d != null"> (¥{{ Number(stock.low_252d).toFixed(2) }})</span>
          </div>
        </div>

        <div class="score-card">
          <div class="sc-header">
            <span class="sc-label">距低点评分 · 3年（20%）</span>
            <span class="sc-value" :style="{ color: getSubScoreColor(stock.dist_score_3y) }">{{ stock.dist_score_3y ?? '—' }}</span>
          </div>
          <el-progress
            v-if="stock.dist_score_3y != null"
            :percentage="stock.dist_score_3y"
            :color="getSubScoreColor(stock.dist_score_3y)"
            :show-text="false"
            :stroke-width="5"
          />
          <div class="sc-detail">
            距3年低点
            <span
              v-if="stock.rise_from_3y_low_pct != null"
              :class="stock.rise_from_3y_low_pct > 0 ? 'chg-up' : 'chg-dn'"
            >
              {{ stock.rise_from_3y_low_pct > 0 ? '+' : '' }}{{ Number(stock.rise_from_3y_low_pct).toFixed(1) }}%
            </span>
            <span v-if="stock.low_756d != null"> (¥{{ Number(stock.low_756d).toFixed(2) }})</span>
          </div>
        </div>
      </div>

      <div class="score-formula-note">
        公式：综合分 = PB×40% + PE×40% + 距低点×20%（亏损股 PE 计 0 分；缺失项按有效权重归一化）
        <span v-if="stock.score_reason"> · {{ stock.score_reason }}</span>
      </div>

      <!-- 风险指标明细 -->
      <div class="risk-detail" v-if="stock.risk_level">
        <div class="rd-header">
          <span class="rd-title">风险指标</span>
          <span v-if="stock.risk_updated_at" class="rd-time">更新 {{ String(stock.risk_updated_at).slice(0, 10) }}</span>
        </div>
        <div class="rd-row">
          <span class="rd-label">资产负债率</span>
          <span :class="stock.ok_debt === 0 ? 'val-danger' : 'val-ok'">
            {{ stock.debt_ratio_pct != null ? Number(stock.debt_ratio_pct).toFixed(1) + '%' : '—' }}
            <span class="rd-flag" v-if="stock.ok_debt === 0">⚠ 偏高</span>
          </span>
        </div>
        <div class="rd-row">
          <span class="rd-label">商誉/无形资产占比</span>
          <span :class="stock.ok_goodwill === 0 ? 'val-danger' : 'val-ok'">
            {{ stock.goodwill_intangibles_pct != null ? Number(stock.goodwill_intangibles_pct).toFixed(1) + '%' : '—' }}
            <span class="rd-flag" v-if="stock.ok_goodwill === 0">⚠ 偏高</span>
          </span>
        </div>
        <div class="rd-row">
          <span class="rd-label">控股股东质押率</span>
          <span :class="stock.ok_pledge === 0 ? 'val-danger' : 'val-ok'">
            {{ stock.controller_pledge_pct != null ? Number(stock.controller_pledge_pct).toFixed(1) + '%' : '—' }}
            <span class="rd-flag" v-if="stock.ok_pledge === 0">⚠ 偏高</span>
          </span>
        </div>
        <div class="rd-row" v-if="stock.is_st">
          <span class="rd-label">ST / 退市风险</span>
          <span class="val-danger">⚠ 存在 ST / 退市警示</span>
        </div>
        <div class="rd-row" v-if="stock.has_major_event">
          <span class="rd-label">重大负面事项</span>
          <span class="val-danger">⚠ 存在重大负面事项</span>
        </div>
      </div>
      <div v-else class="risk-empty-note">
        暂未扫描该股财务风险，可在「估值选股」页执行「财务风险扫描」补齐（自动覆盖自选股）。
      </div>

      <!-- AI 风险分析 -->
      <div class="detail-section" style="margin-top: 16px;">
        <div class="detail-label" style="display: flex; align-items: center; gap: 8px; margin-bottom: 8px;">
          <span>AI 风险分析</span>
          <el-button
            v-if="!aiAnalyzing"
            size="small"
            type="primary"
            @click="runAiAnalysis(stock.ts_code, stock.name)"
          >开始分析</el-button>
          <el-button v-else size="small" type="danger" @click="stopAnalysis">停止</el-button>
        </div>
        <div v-if="aiError" style="color: var(--el-color-danger); font-size: 13px; padding: 4px 0;">{{ aiError }}</div>
        <pre v-if="aiResult" class="ai-result">{{ aiResult }}</pre>
        <div v-if="aiAnalyzing && !aiResult" style="color: var(--el-color-info); font-size: 13px; padding: 4px 0;">
          正在分析中，请稍候（模型冷启动约 1-2 分钟）...
        </div>
      </div>
    </template>
  </el-drawer>
</template>

<script setup lang="ts">
import { computed, watch, onBeforeUnmount } from 'vue'
import { ElMessage } from 'element-plus'
import { useAiAnalysis } from '../composables/useAiAnalysis'

const props = defineProps<{
  visible: boolean
  stock: any | null
  price?: number | null
}>()

const emit = defineEmits(['update:visible'])

const { aiAnalyzing, aiResult, aiError, runAiAnalysis, stopAnalysis } = useAiAnalysis()

const displayPrice = computed<number | null>(() => {
  if (props.price != null && Number.isFinite(props.price)) return props.price
  const v = props.stock?.latest ?? props.stock?.price
  return v != null && Number.isFinite(Number(v)) ? Number(v) : null
})

const peValue = computed<number | null>(() => {
  const v = props.stock?.pe_ttm ?? props.stock?.pe
  return v != null && Number.isFinite(Number(v)) ? Number(v) : null
})

function getScoreColor(score: number): string {
  if (score >= 80) return 'var(--success-color)'
  if (score >= 60) return 'var(--primary-color)'
  return 'var(--warning-color)'
}

function getSubScoreColor(score: number | null | undefined): string {
  if (score == null) return 'var(--text-muted)'
  if (score >= 80) return '#22c55e'
  if (score >= 60) return '#3b82f6'
  return '#f59e0b'
}

function copyCode(tsCode: string) {
  const code = String(tsCode || '').split('.')[0] || ''
  if (!code) return
  navigator.clipboard?.writeText(code).then(
    () => ElMessage.success(`已复制 ${code}`),
    () => ElMessage.info(code)
  )
}

function openF10(tsCode: string) {
  const code = String(tsCode || '').split('.')[0]
  window.open(`https://basic.10jqka.com.cn/${code}/`, '_blank', 'noopener')
}

watch(
  () => [props.visible, props.stock?.ts_code] as const,
  () => {
    stopAnalysis()
    aiResult.value = ''
    aiError.value = ''
  }
)

const onClose = () => {
  stopAnalysis()
  emit('update:visible', false)
}

onBeforeUnmount(() => {
  stopAnalysis()
})
</script>

<style scoped>
.detail-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 14px;
}
.detail-meta { display: flex; flex-direction: column; gap: 2px; }
.detail-code { font-size: 13px; font-weight: 600; font-family: 'SF Mono', 'JetBrains Mono', ui-monospace, monospace; color: var(--text-color); }
.detail-ind { font-size: 12px; color: var(--text-muted); }
.detail-actions { display: flex; gap: 6px; flex-shrink: 0; }

.detail-summary {
  display: flex;
  align-items: center;
  justify-content: space-around;
  padding: 14px 12px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.04);
  border: 1px solid var(--border-color);
  margin-bottom: 12px;
}
[data-theme="light"] .detail-summary { background: rgba(15, 23, 42, 0.025); }
.summary-item { display: flex; flex-direction: column; align-items: center; gap: 2px; }
.summary-value { font-size: 22px; font-weight: 700; font-variant-numeric: tabular-nums; }
.summary-label { font-size: 11px; color: var(--text-muted); }
.summary-divider { width: 1px; height: 32px; background: var(--border-color); }

.price-row {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  margin-bottom: 12px;
}
.pr-item {
  padding: 10px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid var(--border-color);
  text-align: center;
}
[data-theme="light"] .pr-item { background: rgba(15, 23, 42, 0.02); }
.pr-val { font-size: 16px; font-weight: 700; font-variant-numeric: tabular-nums; color: var(--text-color); }
.pr-label { font-size: 11px; color: var(--text-muted); margin-top: 2px; }
.chg-up { color: var(--color-up, #ef4444); }
.chg-dn { color: var(--color-down, #22c55e); }

.score-cards {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.score-card {
  padding: 11px 12px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
[data-theme="light"] .score-card { background: rgba(15, 23, 42, 0.02); }
.sc-header { display: flex; align-items: center; justify-content: space-between; font-size: 12.5px; }
.sc-label { font-weight: 600; color: var(--text-color); }
.sc-value { font-weight: 700; font-size: 14px; font-variant-numeric: tabular-nums; }
.sc-detail { font-size: 12px; color: var(--text-secondary); }

.score-formula-note {
  margin-top: 8px;
  font-size: 11px;
  color: var(--text-muted);
  line-height: 1.5;
}

.risk-detail {
  margin-top: 14px;
  padding: 12px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.03);
  border: 1px solid var(--border-color);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
[data-theme="light"] .risk-detail { background: rgba(15, 23, 42, 0.02); }
.rd-header { display: flex; align-items: center; justify-content: space-between; }
.rd-title { font-size: 13px; font-weight: 600; color: var(--text-color); }
.rd-time { font-size: 11px; color: var(--text-muted); }
.rd-row { display: flex; align-items: center; justify-content: space-between; font-size: 12.5px; font-variant-numeric: tabular-nums; }
.rd-label { color: var(--text-secondary); }
.rd-flag { margin-left: 4px; font-size: 11px; }
.val-ok { color: var(--success-color); font-weight: 600; }
.val-danger { color: var(--danger-color); font-weight: 600; }
.val-muted { color: var(--text-muted); }

.risk-empty-note {
  margin-top: 14px;
  padding: 10px 12px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.03);
  border: 1px dashed var(--border-color);
  font-size: 12px;
  color: var(--text-muted);
}

.risk-pill {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11.5px;
  font-weight: 600;
}
.risk-low { color: #16a34a; background: rgba(22, 163, 74, 0.14); }
.risk-medium { color: #d97706; background: rgba(217, 119, 6, 0.15); }
.risk-high { color: #dc2626; background: rgba(220, 38, 38, 0.15); }

.detail-label { font-size: 13px; font-weight: 600; color: var(--text-color); }
.ai-result {
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 12.5px;
  line-height: 1.65;
  padding: 10px 12px;
  border-radius: 8px;
  background: rgba(0, 0, 0, 0.12);
  max-height: 360px;
  overflow-y: auto;
}
</style>
