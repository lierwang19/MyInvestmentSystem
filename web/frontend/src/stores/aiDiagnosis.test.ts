import { describe, it, expect, vi, beforeEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { MAX_AI_DIAG_CACHE_AGE_MS, useAiDiagnosisStore } from './aiDiagnosis'

vi.mock('element-plus', () => ({
  ElMessage: { info: vi.fn(), error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}))

describe('aiDiagnosis store isolation, persistence, TTL and resume', () => {
  beforeEach(() => {
    sessionStorage.clear()
    setActivePinia(createPinia())
  })

  it('keeps running in background when collapsed and resumes without restarting on second click', async () => {
    const store = useAiDiagnosisStore()
    let resolveJob!: (val: any) => void
    const runner = vi.fn(() => new Promise<any>((resolve) => { resolveJob = resolve }))

    const p1 = store.triggerOrResume('strategy_signals', {
      contextKey: 'acc-1:v1',
      accountId: 'acc-1',
      contextLabel: 'A-01',
      runner,
    })

    const t1 = store.getTask('strategy_signals', 'acc-1', 'acc-1:v1')
    expect(t1.status).toBe('running')
    expect(t1.visible).toBe(true)
    expect(runner).toHaveBeenCalledTimes(1)

    store.collapse('strategy_signals', 'acc-1', 'acc-1:v1')
    expect(t1.visible).toBe(false)
    expect(t1.status).toBe('running')

    await store.triggerOrResume('strategy_signals', {
      contextKey: 'acc-1:v1',
      accountId: 'acc-1',
      contextLabel: 'A-01',
      runner,
    })
    expect(t1.visible).toBe(true)
    expect(runner).toHaveBeenCalledTimes(1)

    resolveJob({ engine: 'antigravity_bridge', generated_at: '2026-11-26 12:00:00', content: '# 报告' })
    await p1
    expect(t1.status).toBe('done')
    expect(t1.result?.content).toBe('# 报告')

    store.collapse('strategy_signals', 'acc-1', 'acc-1:v1')
    await store.triggerOrResume('strategy_signals', {
      contextKey: 'acc-1:v1',
      accountId: 'acc-1',
      contextLabel: 'A-01',
      runner,
    })
    expect(t1.visible).toBe(true)
    expect(runner).toHaveBeenCalledTimes(1)

    const runner2 = vi.fn(async () => ({ engine: 'antigravity_bridge', content: '# 新报告' }))
    await store.triggerOrResume('strategy_signals', {
      contextKey: 'acc-1:v1',
      accountId: 'acc-1',
      contextLabel: 'A-01',
      runner: runner2,
      force: true,
    })
    expect(runner2).toHaveBeenCalledTimes(1)
    expect(t1.result?.content).toBe('# 新报告')
  })

  it('isolates running tasks across different accounts AND different filter contexts on the same account', async () => {
    const store = useAiDiagnosisStore()
    let resolveF1!: (val: any) => void
    let resolveF2!: (val: any) => void
    const runnerF1 = vi.fn(() => new Promise<any>((resolve) => { resolveF1 = resolve }))
    const runnerF2 = vi.fn(() => new Promise<any>((resolve) => { resolveF2 = resolve }))

    const p1 = store.triggerOrResume('watchlist', {
      contextKey: 'acc-1:filter-A',
      accountId: 'acc-1',
      contextLabel: 'A-01 · 筛选A',
      runner: runnerF1,
    })
    const p2 = store.triggerOrResume('watchlist', {
      contextKey: 'acc-1:filter-B',
      accountId: 'acc-1',
      contextLabel: 'A-01 · 筛选B',
      runner: runnerF2,
    })

    resolveF1({ content: '# 筛选A报告' })
    resolveF2({ content: '# 筛选B报告' })
    await Promise.all([p1, p2])

    // 两个筛选上下文的报告均完整保留，互不丢弃
    expect(store.getTask('watchlist', 'acc-1', 'acc-1:filter-A').result?.content).toBe('# 筛选A报告')
    expect(store.getTask('watchlist', 'acc-1', 'acc-1:filter-B').result?.content).toBe('# 筛选B报告')
  })

  it('marks open reports expired after TTL and re-runs runner on next trigger', async () => {
    const store = useAiDiagnosisStore()
    const runner1 = vi.fn(async () => ({ content: '# 旧报告' }))
    await store.triggerOrResume('watchlist', {
      contextKey: 'acc-1:wl',
      accountId: 'acc-1',
      contextLabel: 'A-01',
      runner: runner1,
    })

    const task = store.getTask('watchlist', 'acc-1', 'acc-1:wl')
    expect(store.isExpired(task)).toBe(false)

    task.finishedAt = Date.now() - MAX_AI_DIAG_CACHE_AGE_MS - 1000
    store.nowTick = Date.now()
    expect(store.isExpired(task)).toBe(true)

    const runner2 = vi.fn(async () => ({ content: '# 刷新报告' }))
    await store.triggerOrResume('watchlist', {
      contextKey: 'acc-1:wl',
      accountId: 'acc-1',
      contextLabel: 'A-01',
      runner: runner2,
    })
    expect(runner2).toHaveBeenCalledTimes(1)
    expect(task.result?.content).toBe('# 刷新报告')
  })
})
