import { getCurrentInstance, onDeactivated, onUnmounted } from 'vue'

/**
 * 智能轮询：页面隐藏（document.hidden）时跳过回调执行，切回可见时立即补跑一次；
 * 间隔支持运行时动态变化（例如盘中 8s、非交易时段 60s），每次执行完按最新间隔排期。
 *
 * 在组件 setup 中调用时自动挂 onUnmounted / onDeactivated 清理定时器与事件监听，
 * 防止 keep-alive 页面切走后仍在后台空转或泄漏内存。
 */
export interface UseSmartPollingOptions {
  /** 每次轮询执行的回调（异步安全，执行期间不会重叠触发） */
  callback: () => void | Promise<void>
  /** 计算下一次轮询间隔（毫秒），在每次排期时调用，可随交易状态动态变化 */
  getIntervalMs: () => number
}

export function useSmartPolling({ callback, getIntervalMs }: UseSmartPollingOptions) {
  let timer: ReturnType<typeof setTimeout> | null = null
  let started = false
  let inFlight = false

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
  }

  const runGuarded = async () => {
    if (inFlight) return
    inFlight = true
    try {
      await callback()
    } catch {
      // 轮询单次失败不中断后续排期（与各页面原有 catch 行为一致）
    } finally {
      inFlight = false
    }
  }

  const scheduleNext = () => {
    if (!started) return
    clearTimer()
    timer = setTimeout(tick, Math.max(getIntervalMs(), 0))
  }

  async function tick() {
    timer = null
    if (!started) return
    // 页面隐藏：跳过本次执行，仅保留轻量排期，等待 visibilitychange 切回时补跑
    if (document.hidden) {
      scheduleNext()
      return
    }
    await runGuarded()
    // 回调可能改变了交易状态 → 用最新间隔重新排期；stop() 在回调期间生效时不再排期
    scheduleNext()
  }

  const onVisibilityChange = async () => {
    if (!started || document.hidden) return
    clearTimer()
    await runGuarded()
    scheduleNext()
  }

  /** 启动轮询并立即执行一次（页面隐藏时跳过，切回可见会自动补跑）；重复调用无副作用 */
  const start = () => {
    if (started) return
    started = true
    document.addEventListener('visibilitychange', onVisibilityChange)
    if (!document.hidden) void runGuarded()
    scheduleNext()
  }

  /** 停止轮询：清除定时器与 visibilitychange 监听 */
  const stop = () => {
    started = false
    clearTimer()
    document.removeEventListener('visibilitychange', onVisibilityChange)
  }

  // 组件上下文中使用时自动清理；纯工具/测试环境下手动调用 stop()
  if (getCurrentInstance()) {
    onUnmounted(stop)
    onDeactivated(stop)
  }

  return { start, stop }
}
