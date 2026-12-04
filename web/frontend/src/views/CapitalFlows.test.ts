import { beforeEach, describe, expect, it, vi } from 'vitest'
import { shallowMount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { ElMessageBox } from 'element-plus'
import CapitalFlows from './CapitalFlows.vue'
import { useAccountStore } from '../stores/account'

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), delete: vi.fn() }))
vi.mock('../api', () => ({ default: mocks }))
vi.mock('element-plus', () => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  ElMessageBox: { confirm: vi.fn() },
}))

function mountView(pushMock = vi.fn()) {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAccountStore().switchAccount('acc1')
  return shallowMount(CapitalFlows, {
    global: {
      plugins: [pinia],
      directives: { loading: () => {} },
      config: { globalProperties: { $router: { push: pushMock } } as any },
    },
  })
}

beforeEach(() => { vi.resetAllMocks() })

describe('CapitalFlows account boundaries', () => {
  it('removes old-account rows and exits delete mode while the next account loads', async () => {
    mocks.get.mockResolvedValue({ data: { data: [{ id: 1, flow_type: 'DEPOSIT', amount: 100, date: '2026-11-20' }] } })
    const wrapper = mountView()
    await flushPromises()
    const vm = wrapper.vm as any
    vm.enterDeleteMode()
    expect(vm.deleteMode).toBe(true)
    mocks.get.mockImplementation(() => new Promise(() => {}))
    useAccountStore().switchAccount('acc2')
    expect(vm.flows).toEqual([])
    expect(vm.deleteMode).toBe(false)
    wrapper.unmount()
  })

  it('does not delete rows after changing accounts during the confirmation', async () => {
    mocks.get.mockResolvedValue({ data: { data: [{ id: 1, flow_type: 'DEPOSIT', amount: 100, date: '2026-11-20' }] } })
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

  it('navigates to unified bill entry capital flow tab from go-entry button', async () => {
    mocks.get.mockResolvedValue({ data: { data: [] } })
    const push = vi.fn()
    const wrapper = mountView(push)
    await flushPromises()
    expect(wrapper.find('.add-flow-btn').exists()).toBe(false)
    const entryBtn = wrapper.find('.go-entry-btn')
    expect(entryBtn.exists()).toBe(true)
    await entryBtn.trigger('click')
    expect(push).toHaveBeenCalledWith({
      path: '/data-center/import-flow',
      query: { tab: 'manual', sub: 'capital' },
    })
    wrapper.unmount()
  })

  it('shows latest flow date across all records regardless of active type tab', async () => {
    mocks.get.mockResolvedValue({
      data: {
        data: [
          { id: 1, flow_type: 'DEPOSIT', amount: 10000, date: '2026-11-10', created_at: '2026-11-10 10:00:00' },
          { id: 2, flow_type: 'WITHDRAW', amount: 2000, date: '2026-11-22', created_at: '2026-11-22 15:00:00' },
        ],
      },
    })
    const wrapper = mountView()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.latestFlowInfo?.date).toBe('2026-11-22')
    expect(vm.latestFlowTooltip).toContain('2026-11-22')
    expect(vm.latestFlowTooltip).toContain('转出')

    // 切到“转入”筛选时，最近流水提示仍保持账户全量最新日期
    vm.activeFlowTab = 'DEPOSIT'
    expect(vm.latestFlowInfo?.date).toBe('2026-11-22')
    wrapper.unmount()
  })

  it('renders repo income summary card and repo trades tab, and clears on account switch', async () => {
    mocks.get.mockResolvedValue({
      data: {
        data: [],
        repo_summary: {
          total_net_profit: 7336.27,
          closed_count: 218,
          open_count: 1,
          open_principal: 617000,
          pending_buy_count: 1,
        },
        repo_trades: [
          { id: 11, ts_code: '131810.SZ', name: 'Ｒ-001', principal: 617000, rate: 1.115, buy_date: '2026-12-03', buy_fee: 6.17, return_date: null, net_profit: 0, status: 'OPEN' },
          { id: 10, ts_code: '131810.SZ', name: 'Ｒ-001', principal: 807000, rate: 1.11, buy_date: '2026-11-02', buy_fee: 8.07, return_date: '2026-11-03', net_profit: 16.47, status: 'CLOSED' },
          { id: 9, ts_code: '204001.SH', name: 'GC001', principal: 5000, rate: 2.075, buy_date: null, buy_fee: 0, return_date: '2026-01-05', net_profit: 0, status: 'PENDING_BUY' },
        ],
      },
    })
    const wrapper = mountView()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(wrapper.text()).toContain('逆回购收益')
    expect(wrapper.text()).toContain('+¥7,336.27')
    expect(wrapper.text()).toContain('已结算 218 笔')
    expect(wrapper.text()).toContain('待到期 1 笔')
    expect(wrapper.text()).toContain('待补买入 1 笔')

    vm.activeFlowTab = 'REPO'
    await flushPromises()
    expect(wrapper.text()).toContain('待到期')
    expect(wrapper.text()).toContain('已结算')
    expect(wrapper.text()).toContain('待补买入')
    expect(wrapper.text()).toContain('+¥16.47')

    mocks.get.mockImplementation(() => new Promise(() => {}))
    useAccountStore().switchAccount('acc2')
    expect(vm.repoTrades).toEqual([])
    expect(vm.repoSummary.closed_count).toBe(0)
    wrapper.unmount()
  })

  it('separates FEE (港股通组合费) into its own summary card and tab without cluttering DEPOSIT/WITHDRAW', async () => {
    mocks.get.mockResolvedValue({
      data: {
        data: [
          { id: 1, flow_type: 'DEPOSIT', amount: 10000, date: '2026-11-10', remarks: '银行转证券' },
          { id: 2, flow_type: 'WITHDRAW', amount: 1000, date: '2026-11-15', remarks: '证券转银行' },
          { id: 3, flow_type: 'FEE', amount: 0.02, date: '2026-12-03', remarks: '港股通组合费' },
          { id: 4, flow_type: 'FEE', amount: 0.03, date: '2026-12-02', remarks: '港股通组合费' },
        ],
      },
    })
    const wrapper = mountView()
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.summary.totalDeposit).toBe(10000)
    expect(vm.summary.totalWithdraw).toBe(1000)
    expect(vm.summary.netInvested).toBe(9000)
    expect(vm.summary.totalFee).toBeCloseTo(0.05, 2)
    expect(vm.summary.feeCount).toBe(2)
    // 默认「全部」和「转出」Tab 不混入 FEE 记录
    expect(vm.filteredFlows.map((f: any) => f.id)).toEqual([1, 2])
    vm.activeFlowTab = 'WITHDRAW'
    expect(vm.filteredFlows.map((f: any) => f.id)).toEqual([2])
    // 切到「账户费用」Tab 展示全部 FEE 记录
    vm.activeFlowTab = 'FEE'
    await flushPromises()
    expect(vm.filteredFlows.map((f: any) => f.id)).toEqual([3, 4])
    expect(wrapper.text()).toContain('港股通组合费')
    expect(wrapper.text()).toContain('费用')
    wrapper.unmount()
  })
})
