/**
 * Unit tests for useStickyTableHorizontalScroll composable.
 */
import { describe, it, expect, vi } from 'vitest'
import { defineComponent, h, nextTick, ref, type Ref } from 'vue'
import { mount } from '@vue/test-utils'
import { useStickyTableHorizontalScroll } from './useStickyTableHorizontalScroll'

interface EnvOptions {
    scrollWidth?: number
    clientWidth?: number
    barClientWidth?: number
}

/** 构造带可控 scrollLeft / scrollWidth / clientWidth 的假表格容器与吸底轨道，并挂载宿主组件 */
function setupEnv({ scrollWidth = 0, clientWidth = 0, barClientWidth = 0 }: EnvOptions = {}) {
    const table = document.createElement('div')
    const wrap = document.createElement('div')
    wrap.className = 'el-scrollbar__wrap'
    table.appendChild(wrap)

    let wrapScrollLeft = 0
    Object.defineProperty(wrap, 'scrollWidth', { configurable: true, get: () => scrollWidth })
    Object.defineProperty(wrap, 'clientWidth', { configurable: true, get: () => clientWidth })
    Object.defineProperty(wrap, 'scrollLeft', {
        configurable: true,
        get: () => wrapScrollLeft,
        set: (v: number) => { wrapScrollLeft = v },
    })

    const bar = document.createElement('div')
    let barScrollLeft = 0
    Object.defineProperty(bar, 'clientWidth', { configurable: true, get: () => barClientWidth })
    Object.defineProperty(bar, 'scrollLeft', {
        configurable: true,
        get: () => barScrollLeft,
        set: (v: number) => { barScrollLeft = v },
    })

    const Host = defineComponent({
        setup() {
            const tableRef: Ref<any> = ref(null)
            const stickyBarRef: Ref<HTMLElement | null> = ref(null)
            const api = useStickyTableHorizontalScroll(tableRef, stickyBarRef)
            return { tableRef, stickyBarRef, ...api }
        },
        render: () => h('div'),
    })

    const wrapper = mount(Host)
    // 模拟模板 ref：el-table 与吸底轨道挂载后 Vue 会把 DOM 节点写入这两个 ref
    ;(wrapper.vm as any).tableRef = table
    ;(wrapper.vm as any).stickyBarRef = bar
    return { table, wrap, bar, wrapper, vm: wrapper.vm as any }
}

describe('useStickyTableHorizontalScroll', () => {
    it('detects overflow and computes spacerWidth 1:1 with the track width', async () => {
        const { vm } = setupEnv({ scrollWidth: 2000, clientWidth: 1200, barClientWidth: 500 })
        await nextTick()
        vm.syncMetrics()
        expect(vm.hasHorizontalOverflow).toBe(true)
        expect(vm.maxScrollLeft).toBe(800)
        // spacer = 轨道可视宽 + 表格剩余可滚距离 → 轨道与表格 maxScrollLeft 相等，1:1 同步
        expect(vm.spacerWidth).toBe(500 + 800)
    })

    it('falls back to table scrollWidth when the track has no width', async () => {
        const { vm } = setupEnv({ scrollWidth: 700, clientWidth: 400, barClientWidth: 0 })
        await nextTick()
        vm.syncMetrics()
        expect(vm.spacerWidth).toBe(700)
    })

    it('reports no overflow when the table fits (2px noise threshold)', async () => {
        const { vm } = setupEnv({ scrollWidth: 1002, clientWidth: 1000, barClientWidth: 500 })
        await nextTick()
        vm.syncMetrics()
        expect(vm.hasHorizontalOverflow).toBe(false)
        expect(vm.maxScrollLeft).toBe(2)
    })

    it('syncs sticky bar scrollLeft into the table wrap', async () => {
        const { wrap, bar, vm } = setupEnv({ scrollWidth: 2000, clientWidth: 1200, barClientWidth: 500 })
        await nextTick()
        vm.syncMetrics()
        bar.scrollLeft = 300
        vm.onStickyScroll()
        expect(wrap.scrollLeft).toBe(300)
        expect(vm.scrollLeft).toBe(300)
    })

    it('syncs table scrollLeft back into the sticky bar without echo loops', async () => {
        const { wrap, bar, vm } = setupEnv({ scrollWidth: 2000, clientWidth: 1200, barClientWidth: 500 })
        await nextTick()
        vm.syncMetrics() // syncMetrics 会绑定 wrap 的 passive scroll 监听
        wrap.scrollLeft = 150
        wrap.dispatchEvent(new Event('scroll'))
        expect(bar.scrollLeft).toBe(150)
        expect(vm.scrollLeft).toBe(150)
        // 解锁后再次派发回弹事件：0.5px 阈值必须阻止任何回写
        await Promise.resolve()
        wrap.dispatchEvent(new Event('scroll'))
        expect(bar.scrollLeft).toBe(150)
    })

    it('clamps scrollByDelta at both edges and keeps bar in sync', async () => {
        const { wrap, bar, vm } = setupEnv({ scrollWidth: 2000, clientWidth: 1200, barClientWidth: 500 })
        await nextTick()
        vm.syncMetrics()
        vm.scrollByDelta(-320)
        expect(wrap.scrollLeft).toBe(0)
        vm.scrollByDelta(5000)
        expect(wrap.scrollLeft).toBe(800)
        expect(bar.scrollLeft).toBe(800)
        expect(vm.scrollLeft).toBe(800)
    })

    it('shift+wheel scrolls horizontally and prevents default', async () => {
        const { wrap, bar, vm } = setupEnv({ scrollWidth: 2000, clientWidth: 1200, barClientWidth: 500 })
        await nextTick()
        vm.syncMetrics()
        const wheel = new WheelEvent('wheel', { deltaY: 120, shiftKey: true, cancelable: true })
        vm.handleTableWheel(wheel)
        expect(wheel.defaultPrevented).toBe(true)
        expect(wrap.scrollLeft).toBe(120)
        expect(bar.scrollLeft).toBe(120)
    })

    it('does not intercept plain vertical wheel or wheels carrying deltaX', async () => {
        const { wrap, vm } = setupEnv({ scrollWidth: 2000, clientWidth: 1200, barClientWidth: 500 })
        await nextTick()
        vm.syncMetrics()
        const plain = new WheelEvent('wheel', { deltaY: 120, cancelable: true })
        vm.handleTableWheel(plain)
        expect(plain.defaultPrevented).toBe(false)
        expect(wrap.scrollLeft).toBe(0)

        const bothAxes = new WheelEvent('wheel', { deltaY: 120, deltaX: 30, shiftKey: true, cancelable: true })
        vm.handleTableWheel(bothAxes)
        expect(bothAxes.defaultPrevented).toBe(false)
        expect(wrap.scrollLeft).toBe(0)
    })

    it('resets state and releases listeners when the table is unmounted via v-if', async () => {
        const { wrap, bar, vm } = setupEnv({ scrollWidth: 2000, clientWidth: 1200, barClientWidth: 500 })
        await nextTick()
        vm.syncMetrics()
        expect(vm.hasHorizontalOverflow).toBe(true)
        // 模拟表格被 v-if 卸载：tableRef 置空后 resolveTableWrap 返回 null
        const removeSpy = vi.spyOn(wrap, 'removeEventListener')
        ;(vm as any).tableRef = null
        vm.syncMetrics()
        expect(vm.hasHorizontalOverflow).toBe(false)
        expect(vm.maxScrollLeft).toBe(0)
        expect(vm.scrollLeft).toBe(0)
        expect(removeSpy).toHaveBeenCalledWith('scroll', expect.any(Function))
        // 监听已释放：旧 wrap 上的 scroll 事件不再驱动吸底条
        wrap.scrollLeft = 424
        wrap.dispatchEvent(new Event('scroll'))
        expect(bar.scrollLeft).toBe(0)
    })

    it('re-syncs a desynced sticky bar to the table position, within 0.5px noise left alone', async () => {
        const { wrap, bar, vm } = setupEnv({ scrollWidth: 2000, clientWidth: 1200, barClientWidth: 500 })
        await nextTick()
        vm.syncMetrics()
        wrap.scrollLeft = 150
        bar.scrollLeft = 999 // 模拟切换 Tab / 重新显示后滑块与表格脱节
        vm.syncMetrics()
        expect(bar.scrollLeft).toBe(150)
        expect(vm.scrollLeft).toBe(150)
        // <=0.5px 的亚像素偏差不回写，避免无意义的事件回声
        bar.scrollLeft = 150.4
        vm.syncMetrics()
        expect(bar.scrollLeft).toBe(150.4)
    })

    it('removes listeners on unmount', async () => {
        const { wrap, bar, wrapper, vm } = setupEnv({ scrollWidth: 2000, clientWidth: 1200, barClientWidth: 500 })
        await nextTick()
        vm.syncMetrics()
        wrapper.unmount()
        wrap.scrollLeft = 424
        wrap.dispatchEvent(new Event('scroll'))
        expect(bar.scrollLeft).toBe(0)
    })
})
