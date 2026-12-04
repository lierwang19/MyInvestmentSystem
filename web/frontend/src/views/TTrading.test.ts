import { describe, it, expect, vi, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import TTrading from './TTrading.vue'
import { useAccountStore } from '../stores/account'
import { tTradingService } from '../services/tTrading'
import { holdingsService } from '../services/holdings'
import { ElMessageBox } from 'element-plus'

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  getItems: vi.fn(),
  getQuotes: vi.fn(),
}))

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: mocks.push }),
}))

vi.mock('../services/tTrading', () => ({
  tTradingService: {
    getItems: mocks.getItems,
    importDays: vi.fn(),
    importOne: vi.fn(),
    deleteItem: vi.fn(),
    clearAll: vi.fn(),
  },
}))

vi.mock('../services/quotes', () => ({
  quotesService: {
    getQuotes: mocks.getQuotes,
  },
}))

vi.mock('element-plus', () => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  ElMessageBox: { confirm: vi.fn() },
}))

const tableStub = {
  props: ['data'],
  provide() {
    return { tableData: () => this.data }
  },
  template: '<div class="el-table-stub"><slot /></div>',
}

const colStub = {
  props: ['label', 'prop'],
  inject: ['tableData'],
  template:
    '<div class="el-col-stub" :data-label="label"><div v-for="(row, i) in tableData()" :key="i" :data-row-idx="i"><slot :row="row" /></div></div>',
}

afterEach(() => {
  vi.resetAllMocks()
})

describe('TTrading industry & weight jump', () => {
  it('does not clear another account after a pending confirmation', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const store = useAccountStore()
    store.switchAccount('acc-1')
    mocks.getItems.mockResolvedValue({ data: { status: 'success', data: [] } })
    mocks.getQuotes.mockResolvedValue({ data: { data: {} } })
    let confirm!: (value: any) => void
    vi.mocked(ElMessageBox.confirm).mockImplementation(() => new Promise(resolve => { confirm = resolve }) as any)
    const wrapper = mount(TTrading, {
      global: {
        plugins: [pinia],
        directives: { loading: () => {} },
        stubs: { 'el-table': tableStub, 'el-table-column': colStub, TradeDialog: true, ScreenshotImportDialog: true, StockWorkspaceDrawer: true },
      },
    })
    await flushPromises()
    const vm = wrapper.vm as any
    const pending = vm.doClear()
    store.switchAccount('acc-2')
    confirm('confirm')
    await pending
    expect(tTradingService.clearAll).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('navigates to filtered holdings for current account when clicking L1/L2 industry or weight', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const accountStore = useAccountStore()
    accountStore.accounts = [
      { id: 'acc-1', name: 'A-01' },
      { id: 'acc-2', name: 'A-02' },
    ]
    accountStore.currentAccountId = 'acc-2'
    const switchSpy = vi.spyOn(accountStore, 'switchAccount')

    mocks.getItems.mockResolvedValue({
      data: {
        status: 'success',
        data: [
          {
            id: 1,
            ts_code: '600036.SH',
            name: '招商银行',
            industry_l1: '银行',
            industry: '股份制银行',
            industry_l1_actual: 0.085,
            industry_actual: 0.032,
            base_price: 35.0,
            base_quantity: 1000,
            base_date: '2026-11-20',
            holding_quantity: 1000,
          },
          {
            id: 2,
            ts_code: '510300.SH',
            name: '沪深300ETF',
            industry_l1: '',
            industry: '',
            industry_l1_actual: 0,
            industry_actual: 0,
            base_price: 4.0,
            base_quantity: 1000,
            base_date: '2026-11-20',
            holding_quantity: 1000,
          },
        ],
      },
    })
    mocks.getQuotes.mockResolvedValue({ data: { data: {} } })

    const wrapper = mount(TTrading, {
      global: {
        plugins: [pinia],
        directives: { loading: () => {} },
        stubs: {
          'el-alert': true,
          'el-tag': true,
          'el-table': tableStub,
          'el-table-column': colStub,
          TradeDialog: true,
          ScreenshotImportDialog: true,
          StockWorkspaceDrawer: true,
        },
      },
    })
    await flushPromises()

    const indCol = wrapper.find('[data-label="行业"]')
    const row0 = indCol.find('[data-row-idx="0"]')
    const row1 = indCol.find('[data-row-idx="1"]')

    const buttons = [
      row0.find('button.ind-l1'),
      row0.find('button.ind-weight'),
      row0.find('button.ind-l2'),
      row0.find('button.ind-weight-l2'),
    ]

    for (const btn of buttons) {
      expect(btn.exists()).toBe(true)
      expect(btn.attributes('title')).toContain('A-02')
      expect(btn.attributes('title')).toContain('银行')
      mocks.push.mockClear()
      switchSpy.mockClear()
      await btn.trigger('click')
      expect(switchSpy).toHaveBeenCalledWith('acc-2')
      expect(mocks.push).toHaveBeenCalledWith({
        path: '/holdings',
        query: { l1_industry: '银行' },
      })
    }

    // 无一级行业的条目不渲染跳转按钮
    expect(row1.findAll('button.ind-link-btn').length).toBe(0)

    wrapper.unmount()
  })

  it('renders 7d, 30d, 180d, and 365d import buttons without screenshot import and supports navigation to bill entry', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const accountStore = useAccountStore()
    accountStore.accounts = [
      { id: 'acc-1', name: 'A-01' },
    ]
    accountStore.currentAccountId = 'acc-1'

    mocks.getItems.mockResolvedValue({
      data: { status: 'success', data: [] },
    })
    mocks.getQuotes.mockResolvedValue({ data: { data: {} } })
    vi.mocked(tTradingService.importDays).mockResolvedValue({
      data: { status: 'success', message: 'ok' },
    } as any)

    const wrapper = mount(TTrading, {
      global: {
        plugins: [pinia],
        directives: { loading: () => {} },
        stubs: {
          'el-alert': true,
          'el-tag': true,
          'el-tooltip': { template: '<div class="el-tooltip-stub"><slot /></div>' },
          'el-table': tableStub,
          'el-table-column': colStub,
          TradeDialog: true,
          StockWorkspaceDrawer: true,
        },
      },
    })
    await flushPromises()

    expect(wrapper.find('.action-btn--screenshot').exists()).toBe(false)
    expect(wrapper.find('.latest-record-badge').exists()).toBe(false)

    const btn180 = wrapper.findAll('.action-group-btns button').find(b => b.text().includes('近半年'))
    const btn365 = wrapper.findAll('.action-group-btns button').find(b => b.text().includes('近一年'))
    expect(btn180).toBeTruthy()
    expect(btn365).toBeTruthy()

    await btn180!.trigger('click')
    await flushPromises()
    expect(tTradingService.importDays).toHaveBeenCalledWith('acc-1', 180, 'BUY')

    await btn365!.trigger('click')
    await flushPromises()
    expect(tTradingService.importDays).toHaveBeenCalledWith('acc-1', 365, 'BUY')

    const entryBtn = wrapper.find('.action-btn--entry')
    expect(entryBtn.exists()).toBe(true)
    await entryBtn.trigger('click')
    expect(mocks.push).toHaveBeenCalledWith('/data-center/import-flow')

    wrapper.unmount()
  })
})
