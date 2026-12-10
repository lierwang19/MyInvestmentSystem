import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import TradeDialog from './TradeDialog.vue'
import { useAccountStore } from '../stores/account'

const mocks = vi.hoisted(() => ({ post: vi.fn(), put: vi.fn(), get: vi.fn() }))
vi.mock('../api', () => ({
    default: { post: mocks.post, put: mocks.put, get: mocks.get },
    userMessage: (e: any, fallback: string) => e?.response?.data?.detail || fallback,
}))
vi.mock('element-plus', () => ({
    ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}))

const stock = { ts_code: '600519.SH', name: '贵州茅台', price: 100, quantity: 200000, pb: 3.2 }

function mountDialog(extraProps: Record<string, unknown> = {}) {
    const pinia = createPinia()
    setActivePinia(pinia)
    useAccountStore().switchAccount('acc1')
    return mount(TradeDialog, {
        props: { visible: true, type: 'BUY', stock, ...extraProps },
        global: {
            plugins: [pinia],
            stubs: {
                StockSearch: true,
                'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
                'el-form': { template: '<form><slot /></form>' },
                'el-form-item': { template: '<div><slot /></div>' },
                'el-input-number': true,
                'el-input': true,
                'el-date-picker': true,
                'el-text': { template: '<span><slot /></span>' },
                'el-button': { template: '<button><slot /></button>' },
            },
        },
    })
}

describe('TradeDialog submit contract', () => {
    beforeEach(() => {
        vi.clearAllMocks()
    })

    it('creates a new BUY via POST and carries buy_pb snapshot', async () => {
        mocks.post.mockResolvedValue({ data: { status: 'success', cash_change: -1665.5, id: 42 } })
        const wrapper = mountDialog()
        const vm = wrapper.vm as any
        vm.form.price = 1665.5
        vm.form.amount = 100
        await vm.handleSubmit()
        await flushPromises()

        expect(mocks.post).toHaveBeenCalledWith('/api/transactions/acc1', expect.objectContaining({
            ts_code: '600519.SH',
            trans_type: 'BUY',
            price: 1665.5,
            amount: 100,
            buy_pb: 3.2,
        }))
        expect(mocks.put).not.toHaveBeenCalled()
        expect(wrapper.emitted('success')?.[0]?.[0]).toMatchObject({ transaction_id: 42 })
        wrapper.unmount()
    })

    it('edits an existing SELL atomically via PUT without deleting first', async () => {
        mocks.put.mockResolvedValue({ data: { status: 'success', cash_change: 100, id: 7 } })
        const wrapper = mountDialog({
            type: 'SELL',
            editTransactionId: 7,
            prefillForm: { price: 100, amount: 5000, date: '2026-11-01', remarks: '修正数量' },
        })
        const vm = wrapper.vm as any
        expect(vm.dialogTitle).toContain('修改')
        vm.form.price = 102
        vm.form.amount = 8000
        await vm.handleSubmit()
        await flushPromises()

        expect(mocks.put).toHaveBeenCalledWith('/api/transactions/7', expect.objectContaining({
            trans_type: 'SELL',
            price: 102,
            amount: -8000,
        }))
        // 修改模式沿用后端已有 PB 快照，不重复携带 buy_pb
        const putPayload = mocks.put.mock.calls[0][1]
        expect(putPayload).not.toHaveProperty('buy_pb')
        expect(mocks.post).not.toHaveBeenCalled()
        expect(wrapper.emitted('success')?.[0]?.[0]).toMatchObject({ transaction_id: 7 })
        wrapper.unmount()
    })

    it('surfaces backend detail through userMessage on failure', async () => {
        mocks.put.mockRejectedValue({ response: { status: 409, data: { detail: '修改后卖出超过当时持仓数量，已回滚' } } })
        const wrapper = mountDialog({ type: 'SELL', editTransactionId: 7 })
        const vm = wrapper.vm as any
        vm.form.price = 102
        vm.form.amount = 99999
        await vm.handleSubmit()
        await flushPromises()

        const { ElMessage } = await import('element-plus')
        expect(ElMessage.error).toHaveBeenCalledWith('修改后卖出超过当时持仓数量，已回滚')
        wrapper.unmount()
    })

    it('drops stale out-of-order fx-rate responses and falls back to 0.92 across date changes', async () => {
        let resolveSlow!: (v: any) => void
        const slowPromise = new Promise((r) => { resolveSlow = r })
        mocks.get.mockImplementation((url: string, config?: any) => {
            if (url === '/api/fx-rate') {
                const td = config?.params?.trade_date
                if (td === '2026-11-01') return slowPromise
                if (td === '2026-11-02') return Promise.resolve({ data: { status: 'success', rate: 0.90 } })
                if (td === '2026-11-03') return Promise.reject(new Error('network error'))
                return Promise.resolve({ data: { status: 'success', rate: 0.91 } })
            }
            return Promise.resolve({ data: {} })
        })

        const hkStock = { ts_code: '00700.HK', name: '腾讯控股', price: 300, quantity: 0, pb: 3.0 }
        const wrapper = mountDialog({
            visible: false,
            stock: hkStock,
            prefillForm: { price: 100, amount: 100, date: '2026-11-01' },
        })
        await wrapper.setProps({ visible: true })
        await flushPromises()
        const vm = wrapper.vm as any

        // Switch to 2026-11-02 (resolves fast to 0.90)
        vm.form.date = '2026-11-02'
        await flushPromises()
        expect(vm.effectiveFxRate).toBeCloseTo(0.90, 4)

        // Late response from 2026-11-01 (0.85) MUST be ignored
        resolveSlow({ data: { status: 'success', rate: 0.85 } })
        await flushPromises()
        expect(vm.effectiveFxRate).toBeCloseTo(0.90, 4)

        // Switch to 2026-11-03 where request fails -> MUST NOT reuse 2026-11-02's 0.90, falls back to 0.92
        vm.form.date = '2026-11-03'
        await flushPromises()
        expect(vm.effectiveFxRate).toBeCloseTo(0.92, 4)
        wrapper.unmount()
    })

    it('displays backend reconciliation warning when POST returns warning without holdings_rebuilt=false', async () => {
        mocks.post.mockResolvedValue({
            data: {
                status: 'success',
                cash_change: 50,
                id: 99,
                warning: '600801.SH 2025-02-20 分红发生在清仓复买之后且缺少登记日，请手工核对',
            },
        })
        const wrapper = mountDialog({ type: 'DIVIDEND' })
        const vm = wrapper.vm as any
        vm.form.price = 0.5
        vm.form.amount = 100
        await vm.handleSubmit()
        await flushPromises()

        const { ElMessage } = await import('element-plus')
        expect(ElMessage.warning).toHaveBeenCalledWith(expect.stringContaining('缺少登记日'))
        wrapper.unmount()
    })

    it('allows editing remarks on zero-amount broker-imported DIVIDEND_TAX via PUT without rejecting amount=0 (R20 P1 #3)', async () => {
        mocks.put.mockResolvedValue({ data: { status: 'success', cash_change: 0, id: 88, holdings_rebuilt: true } })
        const wrapper = mountDialog({
            visible: false,
            type: 'DIVIDEND_TAX',
            editTransactionId: 88,
            prefillForm: { price: 0, amount: 0, date: '2025-01-10', remarks: '股息红利差异扣税', total_amt: 10.0 },
        })
        await wrapper.setProps({ visible: true })
        await flushPromises()
        const vm = wrapper.vm as any
        expect(vm.isZeroAmountEquityEdit).toBe(true)
        expect(wrapper.text()).toContain('10.00')
        vm.form.remarks = '股息红利差异扣税 [CYCLE:CLOSED]'
        await vm.handleSubmit()
        await flushPromises()

        expect(mocks.put).toHaveBeenCalledWith('/api/transactions/88', expect.objectContaining({
            ts_code: '600519.SH',
            trans_type: 'DIVIDEND_TAX',
            price: 0,
            amount: 0,
            date: '2025-01-10',
            remarks: '股息红利差异扣税 [CYCLE:CLOSED]',
        }))
        wrapper.unmount()
    })

    it('uses distinct retry idempotency keys for signed +50 vs -50 SPLIT on the same date', async () => {
        sessionStorage.clear()
        mocks.post
            .mockRejectedValueOnce(new Error('network timeout'))
            .mockResolvedValueOnce({ data: { status: 'success', cash_change: 0, id: 101 } })
        const wrapper = mountDialog({ type: 'SPLIT' })
        const vm = wrapper.vm as any
        vm.form.price = 0
        vm.form.date = '2025-07-01'
        vm.form.amount = 50
        await vm.handleSubmit()
        await flushPromises()
        const firstReqId = mocks.post.mock.calls[0][1].client_request_id

        vm.form.amount = -50
        await vm.handleSubmit()
        await flushPromises()
        const secondReqId = mocks.post.mock.calls[1][1].client_request_id

        expect(firstReqId).toBeTruthy()
        expect(secondReqId).toBeTruthy()
        expect(secondReqId).not.toBe(firstReqId)
        wrapper.unmount()
    })
})
