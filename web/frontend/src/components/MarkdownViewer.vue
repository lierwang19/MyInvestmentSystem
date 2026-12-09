<template>
  <div class="md-viewer">
    <div v-if="showToc && h2Toc.length > 1" class="md-toc-bar">
      <span class="md-toc-label">目录</span>
      <button
        v-for="item in h2Toc"
        :key="item.id"
        type="button"
        class="md-toc-chip"
        @click="scrollToSection(item.id)"
      >
        {{ item.text }}
      </button>
    </div>

    <div
      ref="bodyRef"
      class="md-body"
      :class="{ 'is-comfortable': comfortable }"
      :style="maxHeight ? { maxHeight, overflowY: 'auto' } : undefined"
      v-html="rendered.html"
    />
  </div>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import { renderMarkdown } from '../utils/markdown'

const props = withDefaults(
  defineProps<{
    content: string
    maxHeight?: string
    showToc?: boolean
    comfortable?: boolean
    idPrefix?: string
  }>(),
  {
    maxHeight: '',
    showToc: true,
    comfortable: false,
    idPrefix: 'md-sec',
  },
)

const bodyRef = ref<HTMLElement | null>(null)
const rendered = computed(() => renderMarkdown(props.content || '', props.idPrefix))
const h2Toc = computed(() => rendered.value.toc.filter((t) => t.level === 2))

function scrollToSection(id: string) {
  const container = bodyRef.value
  if (!container) return
  const target = container.querySelector(`#${CSS.escape(id)}`) as HTMLElement | null
  if (!target) return
  target.scrollIntoView({ behavior: 'smooth', block: 'start' })
}
</script>

<style scoped>
.md-viewer {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.md-toc-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 8px 10px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-radius: 8px;
}

.md-toc-label {
  font-size: 11px;
  font-weight: 600;
  color: #64748b;
  margin-right: 4px;
  letter-spacing: 0.04em;
}

.md-toc-chip {
  border: 1px solid #dbeafe;
  background: #fff;
  color: #1e40af;
  font-size: 12px;
  padding: 3px 9px;
  border-radius: 999px;
  cursor: pointer;
  transition: all 0.15s ease;
}

.md-toc-chip:hover {
  background: #eff6ff;
  border-color: #93c5fd;
}

.md-body {
  font-size: 14px;
  line-height: 1.75;
  color: var(--text-primary, #1e293b);
  padding: 4px 6px 8px;
  word-break: break-word;
  font-variant-numeric: tabular-nums;
}

.md-body.is-comfortable {
  max-width: 900px;
  margin: 0 auto;
  width: 100%;
  padding: 8px 16px 32px;
  font-size: 14.5px;
  line-height: 1.82;
}

.md-body :deep(.md-h1) {
  font-size: 20px;
  font-weight: 700;
  color: #0f172a;
  margin: 0 0 12px;
  padding-bottom: 8px;
  border-bottom: 2px solid #e2e8f0;
  line-height: 1.35;
}

.md-body :deep(.md-h2) {
  font-size: 16px;
  font-weight: 700;
  color: #1e3a8a;
  margin: 22px 0 10px;
  padding: 4px 0 6px 10px;
  border-left: 3px solid #2563eb;
  border-bottom: 1px solid #e2e8f0;
  line-height: 1.4;
  scroll-margin-top: 12px;
}

.md-body :deep(.md-h3) {
  font-size: 14.5px;
  font-weight: 600;
  color: #0f172a;
  margin: 16px 0 8px;
  line-height: 1.4;
  scroll-margin-top: 12px;
}

.md-body :deep(.md-h4) {
  font-size: 13.5px;
  font-weight: 600;
  color: #334155;
  margin: 12px 0 6px;
}

.md-body :deep(.md-p) {
  margin: 0 0 10px;
}

.md-body :deep(.md-quote) {
  margin: 10px 0 14px;
  padding: 10px 14px;
  background: #f8fafc;
  border-left: 3px solid #3b82f6;
  border-radius: 0 8px 8px 0;
  color: #475569;
  font-size: 13px;
}

.md-body :deep(.md-quote p) {
  margin: 0;
}

.md-body :deep(.md-quote p + p) {
  margin-top: 4px;
}

.md-body :deep(.md-hr) {
  border: none;
  border-top: 1px solid #e2e8f0;
  margin: 16px 0;
}

.md-body :deep(.md-list) {
  margin: 6px 0 12px;
  padding-left: 22px;
}

.md-body :deep(.md-list li) {
  margin-bottom: 6px;
}

.md-body :deep(.md-list li strong) {
  color: #0f172a;
}

.md-body :deep(.md-sub-item) {
  margin-top: 4px;
  padding-left: 12px;
  border-left: 2px solid #e2e8f0;
  color: #475569;
  font-size: 13.5px;
}

.md-body :deep(.md-inline-code) {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12.5px;
  padding: 1px 5px;
  border-radius: 4px;
  background: #f1f5f9;
  color: #0f172a;
}

.md-body :deep(.md-pre) {
  margin: 10px 0 14px;
  padding: 12px 14px;
  border-radius: 8px;
  background: #0f172a;
  color: #e2e8f0;
  overflow-x: auto;
  font-size: 12.5px;
  line-height: 1.6;
}

.md-body :deep(.md-table-wrap) {
  width: 100%;
  overflow-x: auto;
  margin: 12px 0 16px;
  border: 1px solid #e2e8f0;
  border-radius: 8px;
}

.md-body :deep(.md-table) {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
  line-height: 1.5;
}

.md-body :deep(.md-table th) {
  background: #f8fafc;
  color: #334155;
  font-weight: 600;
  padding: 8px 10px;
  border-bottom: 1px solid #cbd5e1;
  white-space: nowrap;
}

.md-body :deep(.md-table td) {
  padding: 7px 10px;
  border-bottom: 1px solid #f1f5f9;
  color: #1e293b;
}

.md-body :deep(.md-table tbody tr:nth-child(even)) {
  background: #fcfdff;
}

.md-body :deep(.md-table tbody tr:hover) {
  background: #f1f5f9;
}

.md-body :deep(.md-table tbody tr:last-child td) {
  border-bottom: none;
}

.md-body :deep(a) {
  color: #2563eb;
  text-decoration: none;
}

.md-body :deep(a:hover) {
  text-decoration: underline;
}
</style>
