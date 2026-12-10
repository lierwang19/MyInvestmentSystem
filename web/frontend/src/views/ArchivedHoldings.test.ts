import { beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, h, inject, provide } from 'vue'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import ArchivedHoldings from './ArchivedHoldings.vue'
import { useAccountStore } from '../stores/account'
import { ElMessage, ElMessageBox } from 'element-plus'

const mocks = vi.hoisted(() => ({
    get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn(),
}))
vi.mock('../api', () => ({ default: mocks }))
vi.mock('element-plus', () => ({
    ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
    ElMessageBox: { confirm: vi.fn() },
}))
// StockDetailDialog 会 import utils/echarts（按需引入封装，仍不需要真实 canvas），本测试只关注归档页逻辑
vi.mock('../utils/echarts', () => ({ default: { init: vi.fn() } }))

// 最小表格 stub：el-table-column 的 #default="scope" 必须拿到 row，否则作用域插槽渲染报错
const ElTableStub = defineComponent({
    name: 'ElTable',
    props: { data: { type: Array, default: () => [] } },
    setup(props, { slots }) {
        provide('stub-table-rows', () => props.data || [])
        return () => h('div', slots.default?.())
    },
})
const ElTableColumnStub = defineComponent({
    name: 'ElTableColumn',
    setup(_props, { slots }) {
        const rows = inject('stub-table-rows', () => []) as () => any[]
        return () => h('div', rows().map((row: any, i: number) =>
            h('div', { key: i }, slots.default?.({ row }))))
    },
})

function mountView() {
    const pinia = createPinia()
    setActivePinia(pinia)
    useAccountStore().switchAccount('acc1')
    return mount(ArchivedHoldings, {
        global: {
            plugins: [pinia],
            stubs: {
                StockDetailDialog: true,
                EmptyState: true,
                'el-table': ElTableStub,
                'el-table-column': ElTableColumnStub,
                'el-icon': true,
                'el-input': true,
                'el-skeleton': true,
                'el-alert': true,
                'el-tag': true,
                'el-button': { template: '<button><slot /></button>' },
                'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
                'el-form': { template: '<form><slot /></form>' },
                'el-form-item': { template: '<div><slot /></div>' },
                'el-input-number': true,
                'el-date-picker': true,
                'el-divider': true,
                'el-tooltip': { template: '<span><slot /></span>' },
            },
        },
    })
}

describe('ArchivedHoldings core logic', () => {
    beforeEach(() => {
        vi.clearAllMocks()
    })

    it('deducts total fees from the manual entry profit preview', async () => {
        mocks.get.mockResolvedValue({ data: { status: 'success', data: [] } })
        const wrapper = mountView()
        await flushPromises()
        const vm = wrapper.vm as any

        vm.manualEntryForm.total_buy_amount = 100000
        vm.manualEntryForm.total_sell_amount = 120000
        vm.manualEntryForm.total_dividend = 5000
        vm.manualEntryForm.total_fees = 320
        // 120000 + 5000 - 100000 - 320 = 24680（修复前为 25000，漏扣费用）
        expect(vm.calculatedProfit).toBe(24680)

        vm.manualEntryForm.total_buy_amount = 0
        expect(vm.calculatedProfitPct).toBe(0)
        wrapper.unmount()
    })

    it('ignores a stale archived-list response after switching accounts', async () => {
        mocks.get.mockResolvedValue({ data: { status: 'success', data: [] } })
        const wrapper = mountView()
        await flushPromises()
        const vm = wrapper.vm as any

        // 挂载请求已落地，改用手动 resolve 精确控制两个竞态请求的返回顺序
        const resolvers: Array<(v: any) => void> = []
        mocks.get.mockImplementation(() => new Promise((resolve) => resolvers.push(resolve)))

        // 连续两次请求（模拟账户 A → B 快速切换）
        void vm.fetchArchived()
        void vm.fetchArchived()
        expect(resolvers.length).toBe(2)

        resolvers[1]({ data: { status: 'success', data: [{ ts_code: '000002.SZ' }] } })
        await flushPromises()
        expect(vm.archivedData).toEqual([{ ts_code: '000002.SZ' }])

        // 旧请求迟到回包不得覆盖新账户数据
        resolvers[0]({ data: { status: 'success', data: [{ ts_code: '600519.SH' }] } })
        await flushPromises()
        expect(vm.archivedData).toEqual([{ ts_code: '000002.SZ' }])
        wrapper.unmount()
    })

    it('formats archived_at as local time without the extra +8h UTC shift', async () => {
        const row = { id: 1, ts_code: '600000.SH', stock_name: '浦发银行', archived_at: '2026-11-01 10:30:00' }
        mocks.get.mockResolvedValue({ data: { status: 'success', data: [row] } })
        const wrapper = mountView()
        await flushPromises()

        // 修复前追加了 'Z'：按 UTC 解析再转本地会显示 18:30（东八区）
        const expected = new Date('2026-11-01T10:30:00').toLocaleString('zh-CN', { hour12: false })
        expect(wrapper.text()).toContain(expected)
        expect(wrapper.text()).not.toContain('18:30')
        wrapper.unmount()
    })

    it('clears the old account list and manual form before the next account loads', async () => {
        mocks.get.mockResolvedValue({ data: { status: 'success', data: [{ id: 1, ts_code: '600519.SH', stock_name: '贵州茅台' }] } })
        const wrapper = mountView()
        await flushPromises()
        const vm = wrapper.vm as any
        vm.showManualEntryDialog()
        vm.manualEntryForm.ts_code = '600519.SH'
        vm.manualEntryForm.stock_name = '贵州茅台'
        mocks.get.mockImplementation(() => new Promise(() => {}))
        useAccountStore().switchAccount('acc2')
        expect(vm.archivedData).toEqual([])
        expect(vm.manualEntryDialogVisible).toBe(false)
        await vm.submitManualEntry()
        expect(mocks.post).not.toHaveBeenCalled()
        wrapper.unmount()
    })

    it('cancels a pending deletion when its account changes before confirmation', async () => {
        mocks.get.mockResolvedValue({ data: { status: 'success', data: [{ id: 1, ts_code: '600519.SH', stock_name: '贵州茅台' }] } })
        const wrapper = mountView()
        await flushPromises()
        const vm = wrapper.vm as any
        let confirm!: (value: any) => void
        vi.mocked(ElMessageBox.confirm).mockImplementation(() => new Promise(resolve => { confirm = resolve }) as any)
        vm.selectedIds = [1]
        const pending = vm.confirmBatchDelete()
        useAccountStore().switchAccount('acc2')
        confirm('confirm')
        await pending
        expect(mocks.delete).not.toHaveBeenCalled()
        wrapper.unmount()
    })

    it('does not close a new-account archive form after the old account save completes', async () => {
        mocks.get.mockResolvedValue({ data: { status: 'success', data: [] } })
        let complete!: (value: any) => void
        mocks.post.mockImplementation(() => new Promise(resolve => { complete = resolve }))
        const wrapper = mountView()
        await flushPromises()
        const vm = wrapper.vm as any
        vm.showManualEntryDialog()
        const pending = vm.submitManualEntry()
        useAccountStore().switchAccount('acc2')
        vm.showManualEntryDialog()
        vm.manualEntryForm.stock_name = '新账户记录'
        complete({ data: { status: 'success' } })
        await pending
        expect(vm.manualEntryDialogVisible).toBe(true)
        expect(vm.manualEntryForm.stock_name).toBe('新账户记录')
        wrapper.unmount()
    })

    it('renders distinct badges for merger-delisted vs regular delisted stocks and omits for active stocks', async () => {
        mocks.get.mockResolvedValue({
            data: {
                status: 'success',
                data: [
                    { id: 1, ts_code: '600837.SH', stock_name: '海通证券', is_delisted: true, delist_type: 'merger', delist_note: '换股吸收合并退市（并入国泰海通）' },
                    { id: 2, ts_code: '600260.SH', stock_name: '凯乐科技', is_delisted: true, delist_type: 'delisted' },
                    { id: 3, ts_code: '002087.SZ', stock_name: '新纺退', is_delisted: false },
                    { id: 4, ts_code: '600519.SH', stock_name: '贵州茅台', is_delisted: false },
                ],
            },
        })
        const wrapper = mountView()
        await flushPromises()

        const mergerBadges = wrapper.findAll('.delisted-badge--merger')
        expect(mergerBadges.length).toBe(1)
        expect(mergerBadges[0]!.text()).toBe('合并退市')
        expect(mergerBadges[0]!.attributes('title')).toContain('国泰海通')

        const allBadges = wrapper.findAll('.delisted-badge')
        expect(allBadges.length).toBe(3)
        expect(allBadges.filter(b => !b.classes().includes('delisted-badge--merger')).map(b => b.text())).toEqual(['已退市', '已退市'])
        wrapper.unmount()
    })

    it('displays latest cleared date badge before manual entry using last_sell_date with archived_at fallback', async () => {
        mocks.get.mockResolvedValue({
            data: {
                status: 'success',
                data: [
                    { id: 1, ts_code: '600000.SH', stock_name: '浦发银行', total_profit: 1000, last_sell_date: '2026-10-15', archived_at: '2026-11-20 10:00:00' },
                    { id: 2, ts_code: '601398.SH', stock_name: '工商银行', total_profit: -500, last_sell_date: '2026-11-18', archived_at: '2026-11-18 15:30:00' },
                    { id: 3, ts_code: '600900.SH', stock_name: '长江电力', total_profit: 800, last_sell_date: '', archived_at: '2026-11-12 09:00:00' },
                ],
            },
        })
        const wrapper = mountView()
        await flushPromises()

        const badge = wrapper.find('.latest-record-badge')
        expect(badge.exists()).toBe(true)
        expect(badge.text()).toContain('最近清仓')
        expect(badge.text()).toContain('2026-11-18')

        // 切到“盈利”过滤或搜索时，最近清仓日期仍基于当前账户全量归档记录
        const vm = wrapper.vm as any
        vm.activeArchivedTab = 'profit'
        expect(vm.latestArchivedInfo?.date).toBe('2026-11-18')
        expect(vm.latestArchivedTooltip).toContain('工商银行')
        wrapper.unmount()
    })

    it('recalculates a selected archive from full ledger via POST /api/archived/{accountId} after confirmation', async () => {
        mocks.get.mockResolvedValue({
            data: {
                status: 'success',
                data: [
                    { id: 10, ts_code: '600000.SH', stock_name: '浦发银行', total_profit: 500, profit_pct: 50 },
                ],
            },
        })
        vi.mocked(ElMessageBox.confirm).mockResolvedValue('confirm' as any)
        mocks.post.mockResolvedValue({
            data: { status: 'success', id: 10, profit: 188.78, profit_pct: 18.78 },
        })
        const wrapper = mountView()
        await flushPromises()
        const vm = wrapper.vm as any

        vm.enterManageMode()
        vm.selectedIds = [10]
        await vm.confirmRecalculateSelected()
        await flushPromises()

        expect(ElMessageBox.confirm).toHaveBeenCalledTimes(1)
        expect(mocks.post).toHaveBeenCalledWith('/api/archived/acc1', {
            ts_code: '600000.SH',
            stock_name: '浦发银行',
            archive_id: 10,
        })
        expect(ElMessage.success).toHaveBeenCalledWith(expect.stringContaining('188.78'))
        expect(vm.manageMode).toBe(false)
        expect(mocks.get).toHaveBeenCalledTimes(2)
        wrapper.unmount()
    })

    it('surfaces backend 409 detail and cancels recalculate if account switches before confirm', async () => {
        mocks.get.mockResolvedValue({
            data: {
                status: 'success',
                data: [
                    { id: 11, ts_code: '600519.SH', stock_name: '贵州茅台', total_profit: 100 },
                ],
            },
        })
        const wrapper = mountView()
        await flushPromises()
        const vm = wrapper.vm as any

        // 1) Backend 409 conflict surfaces detail message cleanly
        vi.mocked(ElMessageBox.confirm).mockResolvedValueOnce('confirm' as any)
        mocks.post.mockRejectedValueOnce({ response: { status: 409, data: { detail: '缺少可验证的快照底仓基线' } } })
        vm.enterManageMode()
        vm.selectedIds = [11]
        await vm.confirmRecalculateSelected()
        expect(ElMessage.error).toHaveBeenCalledWith('缺少可验证的快照底仓基线')
        expect(vm.recalculating).toBe(false)

        // 2) Account switch before confirmation cancels POST
        let confirm!: (v: any) => void
        vi.mocked(ElMessageBox.confirm).mockImplementationOnce(() => new Promise((resolve) => { confirm = resolve }) as any)
        mocks.post.mockClear()
        const pending = vm.confirmRecalculateSelected()
        useAccountStore().switchAccount('acc2')
        confirm('confirm')
        await pending
        expect(mocks.post).not.toHaveBeenCalled()
        expect(vm.recalculating).toBe(false)
        wrapper.unmount()
    })
})
