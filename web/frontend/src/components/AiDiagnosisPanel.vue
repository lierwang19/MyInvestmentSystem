<template>
  <div v-if="visible && (result || loading || error)" class="ai-diag-panel">
    <div class="ai-diag-head">
      <div class="ai-diag-title">
        <el-icon><MagicStick /></el-icon>
        <span>{{ title }}</span>
        <span v-if="contextLabel" class="ai-ctx-tag">{{ contextLabel }}</span>
        <span v-if="result?.engine" class="ai-engine-tag">
          {{ engineLabel(result.engine) }}
        </span>
        <span v-if="expired && !loading && result" class="ai-stale-tag">
          报告已过期（&gt;30分钟）
        </span>
        <span v-if="contextStale && (result || loading)" class="ai-stale-tag">
          当前筛选/数据已变更
        </span>
        <span class="ai-readonly-tag">严格只读 · 仅供人工决策</span>
      </div>
      <div class="ai-diag-actions">
        <span v-if="result?.generated_at && !loading" class="ai-diag-time">{{ result.generated_at }}</span>
        <span v-if="loading && elapsedSec > 0" class="ai-diag-time">已运行 {{ elapsedSec }}s</span>
        <template v-if="result?.content && !loading">
          <el-button link size="small" @click="copyReport">
            <el-icon><DocumentCopy /></el-icon> 复制
          </el-button>
          <el-button link size="small" @click="downloadReport">
            <el-icon><Download /></el-icon> 导出 .md
          </el-button>
          <button type="button" class="ai-reader-btn" @click="readerVisible = true">
            <el-icon><FullScreen /></el-icon>
            <span>沉浸阅读</span>
          </button>
        </template>
        <el-button v-if="!loading || contextStale" link size="small" @click="emit('rerun')">
          <el-icon><Refresh /></el-icon> {{ loading && contextStale ? '按当前条件诊断' : '重新诊断' }}
        </el-button>
        <el-button link size="small" @click="emit('close')">收起</el-button>
      </div>
    </div>

    <div v-if="loading" class="ai-diag-loading">
      <el-icon class="is-loading ai-diag-spinner"><Loading /></el-icon>
      <span>{{ loadingText }}（后台持续运行，切换页面或进行其他操作不会中断{{ elapsedSec > 0 ? ` · 已用时 ${elapsedSec}s` : '' }}）</span>
    </div>
    <div v-else-if="error" class="ai-diag-error">
      <span>{{ error }}</span>
      <el-button link type="primary" size="small" @click="emit('rerun')">重试</el-button>
    </div>
    <MarkdownViewer
      v-else-if="result?.content"
      :content="result.content"
      :max-height="maxHeight"
      :id-prefix="`${idPrefix}-inline`"
    />

    <el-drawer
      v-model="readerVisible"
      size="78%"
      destroy-on-close
      class="ai-diag-drawer"
    >
      <template #header>
        <div class="ai-diag-drawer-head">
          <div class="ai-diag-title">
            <el-icon><MagicStick /></el-icon>
            <span>{{ drawerTitle || title }}</span>
            <span v-if="contextLabel" class="ai-ctx-tag">{{ contextLabel }}</span>
            <span v-if="expired" class="ai-stale-tag">报告已过期（&gt;30分钟）</span>
            <span v-if="contextStale" class="ai-stale-tag">当前筛选/数据已变更</span>
            <span v-if="result?.engine" class="ai-engine-tag">
              {{ engineLabel(result.engine) }}
            </span>
            <span v-if="result?.generated_at" class="ai-diag-time">
              {{ result.generated_at }}
            </span>
          </div>
          <div class="ai-diag-actions">
            <el-button size="small" plain @click="copyReport">
              <el-icon><DocumentCopy /></el-icon> 复制 Markdown
            </el-button>
            <el-button size="small" plain @click="downloadReport">
              <el-icon><Download /></el-icon> 导出 .md
            </el-button>
          </div>
        </div>
      </template>
      <MarkdownViewer
        v-if="result?.content"
        :content="result.content"
        :comfortable="true"
        :id-prefix="`${idPrefix}-drawer`"
      />
    </el-drawer>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import { DocumentCopy, Download, FullScreen, Loading, MagicStick, Refresh } from '@element-plus/icons-vue'
import MarkdownViewer from './MarkdownViewer.vue'

export interface AiDiagnosisResult {
  engine?: string
  generated_at?: string
  content?: string
}

const props = withDefaults(
  defineProps<{
    title: string
    drawerTitle?: string
    visible?: boolean
    loading: boolean
    loadingText?: string
    elapsedSec?: number
    contextLabel?: string
    contextStale?: boolean
    expired?: boolean
    error?: string
    result: AiDiagnosisResult | null
    exportPrefix?: string
    maxHeight?: string
    idPrefix?: string
  }>(),
  {
    drawerTitle: '',
    visible: true,
    loadingText: '正在调用 Antigravity 生成只读诊断与基本面排雷报告，请稍候（通常需 30–90 秒）…',
    elapsedSec: 0,
    contextLabel: '',
    contextStale: false,
    expired: false,
    error: '',
    exportPrefix: 'AI诊断报告',
    maxHeight: '520px',
    idPrefix: 'ai-diag',
  },
)

const emit = defineEmits<{
  (e: 'close'): void
  (e: 'rerun'): void
}>()

const readerVisible = ref(false)

function engineLabel(engine?: string): string {
  if (engine === 'antigravity_bridge') return 'Antigravity'
  if (engine === 'local_llm') return '本地大模型'
  return '规则摘要'
}

async function copyReport() {
  const text = props.result?.content
  if (!text) return
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
    } else {
      const ta = document.createElement('textarea')
      ta.value = text
      ta.style.position = 'fixed'
      ta.style.opacity = '0'
      document.body.appendChild(ta)
      ta.select()
      document.execCommand('copy')
      document.body.removeChild(ta)
    }
    ElMessage.success('已复制 Markdown 报告到剪贴板')
  } catch {
    ElMessage.error('复制失败，请手动选中复制')
  }
}

function downloadReport() {
  const text = props.result?.content
  if (!text) return
  const dateTag = new Date().toISOString().slice(0, 10)
  const blob = new Blob([text], { type: 'text/markdown;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `${props.exportPrefix}_${dateTag}.md`
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  URL.revokeObjectURL(url)
}
</script>

<style scoped>
.ai-diag-panel {
  background: var(--bg-card, #fff);
  border: 1px solid #bfdbfe;
  border-radius: 12px;
  padding: 14px 16px;
  margin-bottom: 12px;
}

.ai-diag-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 10px;
}

.ai-diag-title {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  font-weight: 600;
  font-size: 14px;
  color: #1e40af;
}

.ai-engine-tag {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: #eff6ff;
  color: #1d4ed8;
  font-weight: 500;
}

.ai-readonly-tag {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: #f1f5f9;
  color: #475569;
  font-weight: 400;
}

.ai-diag-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.ai-reader-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  height: 28px;
  padding: 0 12px;
  border: 1px solid rgba(59, 130, 246, 0.35);
  border-radius: 999px;
  background: linear-gradient(135deg, #2563eb 0%, #1d4ed8 100%);
  color: #ffffff;
  font-size: 12px;
  font-weight: 600;
  line-height: 1;
  letter-spacing: 0.01em;
  cursor: pointer;
  box-shadow: 0 1px 3px rgba(37, 99, 235, 0.28);
  transition: background 0.18s ease, box-shadow 0.18s ease, transform 0.15s ease;
}

.ai-reader-btn:hover {
  background: linear-gradient(135deg, #1d4ed8 0%, #1e40af 100%);
  border-color: rgba(147, 197, 253, 0.55);
  box-shadow: 0 3px 10px rgba(29, 78, 216, 0.42);
  transform: translateY(-0.5px);
}

.ai-reader-btn:active {
  transform: translateY(0);
  box-shadow: 0 1px 2px rgba(37, 99, 235, 0.25);
}

.ai-reader-btn:focus-visible {
  outline: 2px solid #60a5fa;
  outline-offset: 2px;
}

.ai-reader-btn .el-icon {
  font-size: 13px;
  color: #ffffff;
}

.ai-diag-time {
  font-size: 12px;
  font-weight: 400;
  color: #94a3b8;
}

.ai-ctx-tag {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(14, 165, 233, 0.12);
  color: #0369a1;
  font-weight: 500;
}

.ai-stale-tag {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  background: rgba(245, 158, 11, 0.14);
  color: #b45309;
  font-weight: 500;
}

.ai-diag-loading {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: #64748b;
  padding: 12px 0;
}

.ai-diag-spinner {
  color: var(--primary-color, #2563eb);
  font-size: 15px;
  flex-shrink: 0;
}

.ai-diag-error {
  display: flex;
  align-items: center;
  gap: 10px;
  font-size: 13px;
  color: var(--danger-color, #dc2626);
  padding: 10px 0;
}

.ai-diag-drawer-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  padding-right: 12px;
}
</style>
