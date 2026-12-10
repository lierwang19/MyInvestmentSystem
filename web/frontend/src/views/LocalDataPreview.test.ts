import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import LocalDataPreview from './LocalDataPreview.vue'

const mocks = vi.hoisted(() => ({ latest: vi.fn(), kline: vi.fn(), valuation: vi.fn() }))
vi.mock('../services/localPreview', async (original) => ({
    ...await original<typeof import('../services/localPreview')>(), localPreviewService: mocks,
}))

function quote(price = 9.62, exact = true) {
    return { status: exact ? 'success' : 'warning', data: { '600000.SH': {
        price, price_date: '2026-10-26', source: 'official', price_basis: 'raw_close',
        is_exact_date: exact, age_calendar_days: exact ? 0 : 1,
    } }, missing: [], carried_forward: exact ? [] : ['600000.SH'] }
}
function financial(pb: number | null = 1.2) {
    return { status: 'warning', data: [{ date: '2026-10-26', pb, pe: null, close: 9.62 }],
        metadata: { diagnostics: [{ date: '2026-10-26', missing_reasons: ['current_total_shares_not_verified'] }] } }
}

describe('local preview user-visible data quality', () => {
    beforeEach(() => {
        vi.resetAllMocks()
        mocks.latest.mockResolvedValue(quote())
        mocks.kline.mockResolvedValue({ status: 'success', data: [], count: 0, metadata: { price_basis: 'qfq_affine' } })
        mocks.valuation.mockResolvedValue(financial())
    })

    it('shows unavailable PE as a dash with a reason, while keeping available PB', async () => {
        const wrapper = mount(LocalDataPreview)
        await flushPromises()
        expect(wrapper.get('[data-testid="pe"]').text()).toBe('—')
        expect(wrapper.get('[data-testid="pb"]').text()).toBe('1.20')
        expect(wrapper.text()).toContain('股本口径待验收')
        expect(wrapper.text()).toContain('线上数据源未切换')
        wrapper.unmount()
    })

    it('never fills a missing price or PB with zero', async () => {
        mocks.latest.mockResolvedValue({ status: 'warning', data: {}, missing: ['600000.SH'], carried_forward: [] })
        mocks.valuation.mockResolvedValue(financial(null))
        const wrapper = mount(LocalDataPreview)
        await flushPromises()
        expect(wrapper.text()).toContain('暂无价格')
        expect(wrapper.get('[data-testid="pb"]').text()).toBe('—')
        expect(wrapper.find('[data-testid="latest-price"]').exists()).toBe(false)
        wrapper.unmount()
    })
    it('labels a cross-checked current-day PE as a candidate rather than a formal PE', async () => {
        const result = financial()
        mocks.valuation.mockResolvedValue({ ...result, data: [{ ...result.data[0], pe_candidate: 18.58 }] })
        const wrapper = mount(LocalDataPreview)
        await flushPromises()
        expect(wrapper.get('[data-testid="pe"]').text()).toBe('18.58')
        expect(wrapper.text()).toContain('当日股本交叉核对候选')
        wrapper.unmount()
    })

    it('keeps the actual date visible for a carried price', async () => {
        mocks.latest.mockResolvedValue(quote(9.62, false))
        const wrapper = mount(LocalDataPreview)
        await flushPromises()
        expect(wrapper.text()).toContain('沿用最近成交价，并非截止日价格')
        expect(wrapper.text()).toContain('2026-10-26')
        wrapper.unmount()
    })

    it('keeps a chart failure separate from a usable raw quote', async () => {
        mocks.kline.mockRejectedValue(new Error('公司行为暂不支持复权，可选择原价查看。'))
        const wrapper = mount(LocalDataPreview)
        await flushPromises()
        expect(wrapper.get('[data-testid="latest-price"]').text()).toBe('9.62')
        expect(wrapper.get('[role="alert"]').text()).toContain('公司行为暂不支持复权')
        expect(wrapper.find('table').exists()).toBe(false)
        wrapper.unmount()
    })

    it('ignores a previous stock request that finishes after a newer query', async () => {
        let finishOld!: (value: ReturnType<typeof quote>) => void
        mocks.latest.mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve }))
        const wrapper = mount(LocalDataPreview)
        await wrapper.get('input[aria-label="股票代码"]').setValue('000001.SZ')
        mocks.latest.mockResolvedValue({ ...quote(), data: { '000001.SZ': { ...quote().data['600000.SH'], price: 11.3 } } })
        await wrapper.get('form').trigger('submit')
        await flushPromises()
        expect(wrapper.get('[data-testid="latest-price"]').text()).toBe('11.30')
        finishOld(quote(99))
        await flushPromises()
        expect(wrapper.get('[data-testid="latest-price"]').text()).toBe('11.30')
        wrapper.unmount()
    })
})
