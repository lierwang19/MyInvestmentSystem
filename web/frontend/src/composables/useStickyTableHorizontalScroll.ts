/**
 * Composable that keeps a horizontal scrollbar pinned (position: sticky) at the
 * bottom of the viewport for very tall tables, pixel-synced 1:1 with the table's
 * own horizontal scroll container (.el-scrollbar__wrap).
 *
 * Usage:
 *   const tableRef = ref<any>(null)
 *   const stickyBarRef = ref<HTMLElement | null>(null)
 *   const { hasHorizontalOverflow, spacerWidth, onStickyScroll, syncMetrics } =
 *       useStickyTableHorizontalScroll(tableRef, stickyBarRef)
 */
import { onUnmounted, ref, type Ref } from 'vue'

export function useStickyTableHorizontalScroll(
    tableRef: Ref<any>,
    stickyBarRef: Ref<HTMLElement | null>
) {
    const hasHorizontalOverflow = ref(false)
    const spacerWidth = ref(0)
    const scrollLeft = ref(0)
    const maxScrollLeft = ref(0)

    let boundWrap: HTMLElement | null = null
    let resizeObserver: ResizeObserver | null = null
    let windowResizeBound = false
    let observedWrap: Element | null = null
    let observedBody: Element | null = null
    let observedBar: Element | null = null
    // 轻量同步锁：只拦截同步赋值立刻触发的回弹事件；
    // 真正的死循环防线是 applyScrollLeft 里的 0.5px 阈值（兼容 jsdom 单元测试）。
    let syncing = false

    const clamp = (value: number, min: number, max: number) => Math.min(Math.max(value, min), max)

    /** 从组件 ref / 原生元素解析表格根节点 */
    const resolveTableEl = (): HTMLElement | null => {
        const target: any = tableRef.value
        if (!target) return null
        const el: any = target.$el ?? target
        return el && typeof el.querySelector === 'function' ? (el as HTMLElement) : null
    }

    /** 表格横向滚动容器：优先 .el-scrollbar__wrap，兜底 .el-table__body-wrapper */
    const resolveTableWrap = (): HTMLElement | null => {
        const el = resolveTableEl()
        if (!el) return null
        return (el.querySelector('.el-scrollbar__wrap') as HTMLElement | null)
            ?? (el.querySelector('.el-table__body-wrapper') as HTMLElement | null)
    }

    const beginSync = () => {
        syncing = true
        // 下一微任务解锁：浏览器稍后派发的 scroll 回弹由 0.5px 阈值兜底拦截
        queueMicrotask(() => { syncing = false })
    }

    /** 同步写入两侧 scrollLeft，|差值| <= 0.5px 时跳过写入以避免事件回声循环 */
    const applyScrollLeft = (value: number) => {
        scrollLeft.value = value
        const wrap = boundWrap ?? resolveTableWrap()
        const bar = stickyBarRef.value
        if (wrap && Math.abs(wrap.scrollLeft - value) > 0.5) wrap.scrollLeft = value
        if (bar && Math.abs(bar.scrollLeft - value) > 0.5) bar.scrollLeft = value
    }

    /** 吸底条 → 表格 */
    const onStickyScroll = () => {
        if (syncing) return
        const bar = stickyBarRef.value
        const wrap = boundWrap ?? resolveTableWrap()
        if (!bar || !wrap) return
        beginSync()
        applyScrollLeft(bar.scrollLeft)
    }

    /** 表格 → 吸底条（以 passive 监听绑定在 wrap 上） */
    const handleTableScroll = () => {
        if (syncing) return
        const wrap = boundWrap
        const bar = stickyBarRef.value
        if (!wrap || !bar) return
        beginSync()
        applyScrollLeft(wrap.scrollLeft)
    }

    /** 左右微调按钮：按 delta 增减并钳位到 [0, maxScrollLeft] */
    const scrollByDelta = (delta: number) => {
        const wrap = boundWrap ?? resolveTableWrap()
        if (!wrap) return
        const target = clamp(wrap.scrollLeft + delta, 0, maxScrollLeft.value)
        beginSync()
        applyScrollLeft(target)
    }

    /** Shift+滚轮 → 横向滚动；普通纵向滚轮一律不拦截 */
    const handleTableWheel = (event: WheelEvent) => {
        if (!event.shiftKey || !hasHorizontalOverflow.value) return
        if (Math.abs(event.deltaY) === 0 || Math.abs(event.deltaX) !== 0) return
        const wrap = boundWrap ?? resolveTableWrap()
        if (!wrap) return
        const target = clamp(wrap.scrollLeft + event.deltaY, 0, maxScrollLeft.value)
        beginSync()
        applyScrollLeft(target)
        event.preventDefault()
    }

    /** 仅在节点变化时重新 observe，避免 RO 初始回调引发 syncMetrics 循环 */
    const bindResizeObservers = (wrap: HTMLElement) => {
        if (typeof ResizeObserver === 'undefined') return
        if (!resizeObserver) resizeObserver = new ResizeObserver(() => syncMetrics())
        const tableEl = resolveTableEl()
        const body = tableEl ? (tableEl.querySelector('.el-table__body') as Element | null) : null
        const bar = stickyBarRef.value
        if (observedWrap !== wrap) {
            if (observedWrap) resizeObserver.unobserve(observedWrap)
            resizeObserver.observe(wrap)
            observedWrap = wrap
        }
        if (observedBody !== body) {
            if (observedBody) resizeObserver.unobserve(observedBody)
            if (body) resizeObserver.observe(body)
            observedBody = body
        }
        if (observedBar !== bar) {
            if (observedBar) resizeObserver.unobserve(observedBar)
            if (bar) resizeObserver.observe(bar)
            observedBar = bar
        }
    }

    /** wrap 节点变化（如 loading v-if 重建表格）时先解绑旧监听再绑新监听 */
    const bindWrap = (wrap: HTMLElement) => {
        if (wrap !== boundWrap) {
            if (boundWrap) boundWrap.removeEventListener('scroll', handleTableScroll)
            wrap.addEventListener('scroll', handleTableScroll, { passive: true })
            boundWrap = wrap
        }
        if (!windowResizeBound) {
            window.addEventListener('resize', syncMetrics)
            windowResizeBound = true
        }
        bindResizeObservers(wrap)
    }

    /** 重算溢出状态 / maxScrollLeft / spacerWidth，并完成必要的重新绑定 */
    const syncMetrics = () => {
        const wrap = resolveTableWrap()
        if (!wrap) {
            // 表格被 v-if 卸载：重置状态并释放监听，避免持有已卸载 DOM
            hasHorizontalOverflow.value = false
            maxScrollLeft.value = 0
            scrollLeft.value = 0
            unbind()
            return
        }
        bindWrap(wrap)
        const overflow = wrap.scrollWidth - wrap.clientWidth
        maxScrollLeft.value = Math.max(0, overflow)
        hasHorizontalOverflow.value = overflow > 2
        scrollLeft.value = wrap.scrollLeft
        const bar = stickyBarRef.value
        // 轨道两侧各有箭头按钮导致 track.clientWidth < wrap.clientWidth：
        // spacer = 轨道可视宽 + 表格剩余可滚距离 → 轨道 maxScroll == 表格 maxScroll，1:1 同步
        spacerWidth.value = bar && bar.clientWidth > 0 ? bar.clientWidth + maxScrollLeft.value : wrap.scrollWidth
        // Tab 切换 / 重新显示后滑块可能与表格脱节：以表格位置为准回写吸底条
        if (bar && Math.abs(bar.scrollLeft - wrap.scrollLeft) > 0.5) {
            beginSync()
            bar.scrollLeft = wrap.scrollLeft
        }
    }

    const bind = () => {
        const wrap = resolveTableWrap()
        if (wrap) bindWrap(wrap)
    }

    /** 释放全部监听器与 ResizeObserver */
    const unbind = () => {
        if (boundWrap) boundWrap.removeEventListener('scroll', handleTableScroll)
        boundWrap = null
        if (resizeObserver) {
            resizeObserver.disconnect()
            resizeObserver = null
        }
        observedWrap = null
        observedBody = null
        observedBar = null
        if (windowResizeBound) {
            window.removeEventListener('resize', syncMetrics)
            windowResizeBound = false
        }
    }

    onUnmounted(unbind)

    return {
        hasHorizontalOverflow,
        spacerWidth,
        scrollLeft,
        maxScrollLeft,
        onStickyScroll,
        handleTableWheel,
        scrollByDelta,
        syncMetrics,
        bind,
        unbind,
    }
}
