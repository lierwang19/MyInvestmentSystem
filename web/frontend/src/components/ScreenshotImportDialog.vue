<template>
  <el-dialog
    v-model="visible"
    title="截图识别导入交易"
    width="92vw"
    :style="{ maxWidth: '1200px' }"
    :before-close="handleClose"
    destroy-on-close
  >
    <ScreenshotImportPanel
      ref="panelRef"
      :active="visible"
      :show-cancel="true"
      @cancel="handleClose"
      @completed="handleCompleted"
      @success="(payload) => emit('success', payload)"
    />
  </el-dialog>
</template>

<script setup lang="ts">
import { ref, computed } from 'vue'
import ScreenshotImportPanel from './ScreenshotImportPanel.vue'

const props = defineProps<{ visible: boolean }>()
const emit = defineEmits<{
  (e: 'update:visible', v: boolean): void
  (e: 'success', payload: { accountId: string }): void
}>()

const visible = computed({
  get: () => props.visible,
  set: (v) => emit('update:visible', v),
})

const panelRef = ref<InstanceType<typeof ScreenshotImportPanel> | null>(null)

function handleClose() {
  if (!panelRef.value?.parsing && !panelRef.value?.importing) {
    panelRef.value?.resetUpload()
    emit('update:visible', false)
  }
}

function handleCompleted() {
  panelRef.value?.resetUpload()
  emit('update:visible', false)
}

const selectedAccountId = computed({
  get: () => panelRef.value?.selectedAccountId ?? '',
  set: (v: string) => {
    if (panelRef.value) panelRef.value.selectedAccountId = v
  },
})

const selectedFile = computed({
  get: () => panelRef.value?.selectedFile ?? null,
  set: (v: File | null) => {
    if (panelRef.value) panelRef.value.selectedFile = v
  },
})

const selectedYear = computed({
  get: () => panelRef.value?.selectedYear ?? new Date().getFullYear(),
  set: (v: number) => {
    if (panelRef.value) panelRef.value.selectedYear = v
  },
})

const rows = computed({
  get: () => panelRef.value?.rows ?? [],
  set: (v: any[]) => {
    if (panelRef.value) panelRef.value.rows = v
  },
})

const checkedValid = computed(() => panelRef.value?.checkedValid ?? [])
const previewDuplicates = computed(() => panelRef.value?.previewDuplicates ?? [])
const previewId = computed(() => panelRef.value?.previewId)
const parseResult = computed({
  get: () => panelRef.value?.parseResult ?? false,
  set: (v: boolean) => {
    if (panelRef.value) panelRef.value.parseResult = v
  },
})
const parsing = computed(() => panelRef.value?.parsing ?? false)
const importing = computed(() => panelRef.value?.importing ?? false)
const detectedAccount = computed(() => panelRef.value?.detectedAccount ?? null)
const accountMismatch = computed(() => panelRef.value?.accountMismatch ?? false)
const detectedYear = computed(() => panelRef.value?.detectedYear ?? null)
const appliedYear = computed(() => panelRef.value?.appliedYear)
const liveSummary = computed(() => panelRef.value?.liveSummary ?? {
  total: 0, matched: 0, unmatched: 0, ambiguous: 0, duplicates: 0, pendingBasis: 0,
})

const doParse = async () => { await panelRef.value?.doParse() }
const doImport = async () => { await panelRef.value?.doImport() }
const resetUpload = () => { panelRef.value?.resetUpload() }

defineExpose({
  selectedAccountId,
  selectedFile,
  selectedYear,
  rows,
  checkedValid,
  previewDuplicates,
  previewId,
  parseResult,
  parsing,
  importing,
  detectedAccount,
  accountMismatch,
  detectedYear,
  appliedYear,
  liveSummary,
  doParse,
  doImport,
  resetUpload,
  handleClose,
})
</script>
