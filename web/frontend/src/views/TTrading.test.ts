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

  it('filters displayed items by selected days range and merges 现价/涨跌 before 持仓数量', async () => {
    const pinia = createPinia()
    setActivePinia(pinia)
    const accountStore = useAccountStore()
    accountStore.accounts = [{ id: 'acc-1', name: 'A-01' }]
    accountStore.currentAccountId = 'acc-1'

    const now = Date.now()
    const fmtDate = (daysAgo: number) => {
      const d = new Date(now - daysAgo * 86400000)
      const parts = new Intl.DateTimeFormat('en-US', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
      }).formatToParts(d)
      const y = parts.find(p => p.type === 'year')!.value
      const m = parts.find(p => p.type === 'month')!.value
      const day = parts.find(p => p.type === 'day')!.value
      return `${y}-${m}-${day}`
    }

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
            base_date: fmtDate(10),
            holding_quantity: 1000,
          },
          {
            id: 2,
            ts_code: '600519.SH',
            name: '贵州茅台',
            industry_l1: '食品饮料',
            industry: '白酒',
            industry_l1_actual: 0.1,
            industry_actual: 0.1,
            base_price: 1500.0,
            base_quantity: 100,
            base_date: fmtDate(200),
            holding_quantity: 100,
          },
        ],
      },
    })
    mocks.getQuotes.mockResolvedValue({
      data: {
        data: {
          '600036.SH': { price: 38.5 },
          '600519.SH': { price: 1425.0 },
        },
      },
    })
    vi.mocked(tTradingService.importDays).mockResolvedValue({
      data: { status: 'success', imported: 0, total: 2, message: 'ok' },
    } as any)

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
          StockWorkspaceDrawer: true,
        },
      },
    })
    await flushPromises()

    // 单行顶栏：模式切换与时间筛选合并在同一行 .t-topbar，不再渲染独立 .action-bar
    expect(wrapper.find('.action-bar').exists()).toBe(false)
    expect(wrapper.find('.t-topbar .t-seg').exists()).toBe(true)
    expect(wrapper.find('.t-topbar .action-group-btns').exists()).toBe(true)

    // 列顺序与命名：现价/涨跌 合并列，紧跟 持仓数量，无旧列 现价 / 涨跌幅 / 真实持仓
    const colLabels = wrapper.findAll('.el-col-stub').map(c => c.attributes('data-label'))
    expect(colLabels).not.toContain('现价')
    expect(colLabels).not.toContain('涨跌幅')
    expect(colLabels).not.toContain('真实持仓')
    const priceIdx = colLabels.indexOf('现价/涨跌')
    const qtyIdx = colLabels.indexOf('持仓数量')
    expect(priceIdx).toBeGreaterThan(-1)
    expect(qtyIdx).toBe(priceIdx + 1)

    // 现价/涨跌 渲染样式（对齐持仓分析）
    const priceCol = wrapper.find('[data-label="现价/涨跌"]')
    const row0 = priceCol.find('[data-row-idx="0"]')
    expect(row0.find('.p-val').text()).toBe('¥38.50')
    expect(row0.find('.p-chg.chg-up').text()).toBe('▲10.00%')
    const row1 = priceCol.find('[data-row-idx="1"]')
    expect(row1.find('.p-val').text()).toBe('¥1425.00')
    expect(row1.find('.p-chg.chg-dn').text()).toBe('▼5.00%')

    // 点击近一年买入 -> 显示 2 条；再点击近30天买入 -> 仅显示 10 天前那 1 条
    const btn365 = wrapper.findAll('.action-group-btns button').find(b => b.text().includes('近一年'))!
    const btn30 = wrapper.findAll('.action-group-btns button').find(b => b.text().includes('近30天'))!
    const btnAll = wrapper.findAll('.action-group-btns button').find(b => b.text().trim() === '全部')!

    await btn365.trigger('click')
    await flushPromises()
    expect(btn365.classes()).toContain('is-active')
    expect(wrapper.find('[data-label="代码"]').findAll('[data-row-idx]').length).toBe(2)

    await btn30.trigger('click')
    await flushPromises()
    expect(btn30.classes()).toContain('is-active')
    expect(btn365.classes()).not.toContain('is-active')
    const codeRowsAfter30 = wrapper.find('[data-label="代码"]').findAll('[data-row-idx]')
    expect(codeRowsAfter30.length).toBe(1)
    expect(codeRowsAfter30[0].text()).toContain('600036.SH')

    // 点击「全部」恢复显示全部 2 条
    await btnAll.trigger('click')
    await flushPromises()
    expect(btnAll.classes()).toContain('is-active')
    expect(wrapper.find('[data-label="代码"]').findAll('[data-row-idx]').length).toBe(2)

    wrapper.unmount()
  })
})
