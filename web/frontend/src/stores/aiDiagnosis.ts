import { defineStore } from 'pinia'
import { reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import type { AiDiagnosisResult } from '../components/AiDiagnosisPanel.vue'

export type AiDiagModule = 'strategy_signals' | 'watchlist' | 'stock_pool'

export interface AiDiagTaskState {
  status: 'idle' | 'running' | 'done' | 'error'
  visible: boolean
  contextKey: string
  accountId: string
  contextLabel: string
  startedAt: number | null
  finishedAt: number | null
  result: AiDiagnosisResult | null
  error: string
  runSeq: number
}

export interface TriggerAiDiagOptions {
  contextKey: string
  accountId: string
  contextLabel: string
  runner: () => Promise<AiDiagnosisResult>
  force?: boolean
}

const STORAGE_PREFIX = 'invest-ai-diag-v3:'
export const MAX_AI_DIAG_CACHE_AGE_MS = 30 * 60 * 1000

function scopeKey(mod: AiDiagModule, accountId?: string | null): string {
  const acc = String(accountId || '').trim() || '__none__'
  return `${mod}::${acc}`
}

function fullKey(mod: AiDiagModule, accountId: string, contextKey: string): string {
  return `${scopeKey(mod, accountId)}::${contextKey || '__default__'}`
}

function createEmptyTask(accountId = '', contextKey = ''): AiDiagTaskState {
  return {
    status: 'idle',
    visible: false,
    contextKey,
    accountId,
    contextLabel: '',
    startedAt: null,
    finishedAt: null,
    result: null,
    error: '',
    runSeq: 0,
  }
}

function isCacheFresh(finishedAt: number | null, now = Date.now()): boolean {
  if (typeof finishedAt !== 'number' || !Number.isFinite(finishedAt)) return false
  return now - finishedAt >= 0 && now - finishedAt <= MAX_AI_DIAG_CACHE_AGE_MS
}

function loadCachedTask(key: string, accountId: string, contextKey: string): AiDiagTaskState {
  const base = createEmptyTask(accountId, contextKey)
  try {
    const raw = sessionStorage.getItem(STORAGE_PREFIX + key)
    if (!raw) return base
    const parsed = JSON.parse(raw)
    const finishedAt = typeof parsed?.finishedAt === 'number' ? parsed.finishedAt : null
    if (parsed && parsed.result?.content && isCacheFresh(finishedAt)) {
      base.status = 'done'
      base.visible = false
      base.contextKey = String(parsed.contextKey || contextKey)
      base.accountId = String(parsed.accountId || accountId)
      base.contextLabel = String(parsed.contextLabel || '')
      base.finishedAt = finishedAt
      base.result = parsed.result
    } else {
      sessionStorage.removeItem(STORAGE_PREFIX + key)
    }
  } catch {
    // ignore storage errors
  }
  return base
}

function saveCachedTask(key: string, state: AiDiagTaskState) {
  try {
    if (state.status === 'done' && state.result?.content) {
      sessionStorage.setItem(
        STORAGE_PREFIX + key,
        JSON.stringify({
          contextKey: state.contextKey,
          accountId: state.accountId,
          contextLabel: state.contextLabel,
          finishedAt: state.finishedAt,
          result: state.result,
        }),
      )
    }
  } catch {
    // ignore storage quota errors
  }
}

export const useAiDiagnosisStore = defineStore('aiDiagnosis', () => {
  // 按 (module, accountId, contextKey) 完全隔离，同账户切换筛选并发诊断也不互相丢弃结果
  const taskMap = reactive<Record<string, AiDiagTaskState>>({})
  // 记录每个 (module, accountId) 当前展示的 contextKey
  const activeContextMap = reactive<Record<string, string>>({})

  const nowTick = ref(Date.now())
  let timer: ReturnType<typeof setInterval> | null = null

  function hasAnyRunningOrVisibleDone(): boolean {
    return Object.values(taskMap).some(
      (t) => t.status === 'running' || (t.visible && t.status === 'done'),
    )
  }

  function ensureTicker() {
    if (timer) return
    nowTick.value = Date.now()
    timer = setInterval(() => {
      nowTick.value = Date.now()
      if (!hasAnyRunningOrVisibleDone() && timer) {
        clearInterval(timer)
        timer = null
      }
    }, 1000)
  }

  function getTask(
    mod: AiDiagModule,
    accountId?: string | null,
    contextKey?: string | null,
  ): AiDiagTaskState {
    const acc = String(accountId || '').trim()
    const sKey = scopeKey(mod, acc)
    const desiredCtx = contextKey != null && contextKey !== '' ? contextKey : (activeContextMap[sKey] || '')
    // 优先命中当前上下文对应的任务；若未启动则回退展示同账户最近一次打开的任务（由 contextStale 提示）
    if (desiredCtx) {
      const fKey = fullKey(mod, acc, desiredCtx)
      if (taskMap[fKey]) return taskMap[fKey]
    }
    const activeCtx = activeContextMap[sKey]
    if (activeCtx) {
      const activeKey = fullKey(mod, acc, activeCtx)
      if (taskMap[activeKey]) return taskMap[activeKey]
    }
    const fallbackKey = fullKey(mod, acc, desiredCtx)
    if (!taskMap[fallbackKey]) {
      taskMap[fallbackKey] = loadCachedTask(fallbackKey, acc, desiredCtx)
    }
    return taskMap[fallbackKey]
  }

  function isExpired(task: AiDiagTaskState): boolean {
    if (task.status !== 'done' || !task.finishedAt) return false
    return !isCacheFresh(task.finishedAt, nowTick.value)
  }

  function getElapsedSec(
    mod: AiDiagModule,
    accountId?: string | null,
    contextKey?: string | null,
  ): number {
    const t = getTask(mod, accountId, contextKey)
    if (t.status !== 'running' || !t.startedAt) return 0
    return Math.max(0, Math.floor((nowTick.value - t.startedAt) / 1000))
  }

  function collapse(
    mod: AiDiagModule,
    accountId?: string | null,
    contextKey?: string | null,
  ) {
    const t = getTask(mod, accountId, contextKey)
    t.visible = false
    if (t.status === 'running') {
      ElMessage.info('已收起面板，AI 诊断继续在后台运行，随时可再次点击「AI 诊断中」继续查看')
    }
  }

  async function triggerOrResume(mod: AiDiagModule, opts: TriggerAiDiagOptions): Promise<void> {
    const acc = String(opts.accountId || '').trim()
    const sKey = scopeKey(mod, acc)
    const fKey = fullKey(mod, acc, opts.contextKey)
    if (!taskMap[fKey]) {
      taskMap[fKey] = loadCachedTask(fKey, acc, opts.contextKey)
    }
    const t = taskMap[fKey]
    activeContextMap[sKey] = opts.contextKey
    const force = Boolean(opts.force)

    // 1. 同模块+同账户+同上下文正在后台运行且非强制重跑：恢复展示
    if (t.status === 'running' && !force) {
      if (!t.visible) {
        t.visible = true
        ElMessage.info('AI 深度诊断正在后台继续运行，已恢复展示')
      }
      return
    }

    // 2. 同模块+同账户+同上下文已有未过期结果且非强制重跑：恢复展示
    if (t.status === 'done' && t.result?.content && isCacheFresh(t.finishedAt) && !force) {
      t.visible = true
      ensureTicker()
      return
    }

    // 3. 启动独立槽位的后台任务（同账户其他筛选上下文的在途任务不受影响）
    const seq = ++t.runSeq
    t.status = 'running'
    t.visible = true
    t.contextKey = opts.contextKey
    t.accountId = acc
    t.contextLabel = opts.contextLabel
    t.startedAt = Date.now()
    t.finishedAt = null
    t.result = null
    t.error = ''
    ensureTicker()

    try {
      const data = await opts.runner()
      if (seq !== t.runSeq) return
      const doneNow = Date.now()
      nowTick.value = doneNow
      t.status = 'done'
      t.result = data
      t.finishedAt = doneNow
      t.error = ''
      saveCachedTask(fKey, t)
    } catch (err: any) {
      if (seq !== t.runSeq) return
      const msg = err?.response?.data?.detail || err?.message || 'AI 深度诊断失败，请稍后重试'
      t.status = 'error'
      t.error = msg
      t.finishedAt = Date.now()
      ElMessage.error(msg)
    }
  }

  return {
    taskMap,
    activeContextMap,
    nowTick,
    getTask,
    isExpired,
    getElapsedSec,
    collapse,
    triggerOrResume,
  }
})
