import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, onMounted } from 'vue'
import { mount } from '@vue/test-utils'
import { useSmartPolling } from './useSmartPolling'

// jsdom 的 document.hidden 是只读 getter，重定义为可控开关
let hidden = false
beforeEach(() => {
  hidden = false
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
  vi.useFakeTimers()
})
afterEach(() => {
  vi.useRealTimers()
  document.dispatchEvent(new Event('visibilitychange')) // 清理残留监听
})

function mountHarness(getIntervalMs: () => number) {
  const callback = vi.fn()
  let polling: ReturnType<typeof useSmartPolling> | null = null
  const TestComp = defineComponent({
    setup() {
      polling = useSmartPolling({ callback, getIntervalMs })
      onMounted(() => polling!.start())
      return () => null
    },
  })
  const wrapper = mount(TestComp)
  return { callback, polling: polling!, wrapper }
}

describe('useSmartPolling', () => {
  it('starts immediately and repeats at the dynamic interval', async () => {
    const getIntervalMs = vi.fn(() => 1000)
    const { callback } = mountHarness(getIntervalMs)
    expect(callback).toHaveBeenCalledTimes(1) // start() 立即执行一次

    await vi.advanceTimersByTimeAsync(1000)
    expect(callback).toHaveBeenCalledTimes(2)

    // 间隔动态变化（如盘中→非交易时段）：t=2000 的排期仍是旧值 1000，
    // 该次执行完成后按新值 5000 排期 → t=7000 才第 4 次
    getIntervalMs.mockReturnValue(5000)
    await vi.advanceTimersByTimeAsync(1000) // t=2000：旧排期命中 → 第 3 次，并按 5000ms 重新排期
    expect(callback).toHaveBeenCalledTimes(3)
    await vi.advanceTimersByTimeAsync(4000) // t=6000：新间隔未到期
    expect(callback).toHaveBeenCalledTimes(3)
    await vi.advanceTimersByTimeAsync(1000) // t=7000：第 4 次
    expect(callback).toHaveBeenCalledTimes(4)
  })

  it('skips callback executions while document.hidden', async () => {
    const { callback } = mountHarness(() => 1000)
    expect(callback).toHaveBeenCalledTimes(1)

    hidden = true
    await vi.advanceTimersByTimeAsync(5000) // 隐藏期间排期照常但回调全部跳过
    expect(callback).toHaveBeenCalledTimes(1)
  })

  it('runs immediately and re-arms as soon as the page becomes visible again', async () => {
    const { callback } = mountHarness(() => 1000)
    hidden = true
    await vi.advanceTimersByTimeAsync(3000)
    expect(callback).toHaveBeenCalledTimes(1)

    hidden = false
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(0) // 无需等待完整间隔，切回可见立即补跑
    expect(callback).toHaveBeenCalledTimes(2)

    await vi.advanceTimersByTimeAsync(1000) // 恢复后按正常间隔继续轮询
    expect(callback).toHaveBeenCalledTimes(3)
  })

  it('stop() clears the timer and visibility listener', async () => {
    const { callback, polling } = mountHarness(() => 1000)
    polling.stop()

    hidden = false
    document.dispatchEvent(new Event('visibilitychange')) // stop 后事件不再触发回调
    await vi.advanceTimersByTimeAsync(0)
    await vi.advanceTimersByTimeAsync(10000)
    expect(callback).toHaveBeenCalledTimes(1)
  })

  it('unmount cleans up timers and listeners (no leak)', async () => {
    const { callback, wrapper } = mountHarness(() => 1000)
    wrapper.unmount() // onUnmounted → stop()

    hidden = false
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(10000)
    expect(callback).toHaveBeenCalledTimes(1)
  })
})
