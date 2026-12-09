import { describe, it, expect, vi, afterEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import Watchlist from './Watchlist.vue'
const mocks = vi.hoisted(() => ({ getItems: vi.fn(), importFile: vi.fn(), success: vi.fn(), error: vi.fn(), apiGet: vi.fn() }))
vi.mock('vue-router', () => ({ useRouter: () => ({ push: vi.fn() }) }))
vi.mock('../services/watchlist', () => ({ watchlistService: mocks }))
vi.mock('../api', () => ({ default: { get: mocks.apiGet } }))
vi.mock('element-plus', () => ({ ElMessage: { success: mocks.success, error: mocks.error, warning: vi.fn() }, ElMessageBox: {} }))
const options = () => ({ global: { plugins: [createPinia()], directives: { loading: () => {} }, stubs: {
  'el-autocomplete': true, 'el-input': true, 'el-icon': true, 'el-empty': true, 'el-table': true, 'el-table-column': true, 'el-skeleton': true,
  'StockWorkspaceDrawer': true, 'StockRiskScoreDrawer': true,
  'el-dialog': { props: ['modelValue'], template: '<section v-if="modelValue"><slot/><slot name="footer"/></section>' },
  'el-button': { props: ['disabled','loading'], template: '<button :disabled="disabled || loading"><slot/></button>' },
} } })
afterEach(() => vi.resetAllMocks())
describe('broker watchlist import', () => {
  it('previews the real file first and commits only after import is clicked', async () => {
    mocks.apiGet.mockResolvedValue({ data: {} })
    mocks.getItems.mockResolvedValue({ data: { data: [], accounts: [] } })
    mocks.importFile.mockResolvedValueOnce({ data: { counts: { new: 2, restore: 0, existing: 1 }, items: [], skipped: [{ reason: '北交所股票已自动剔除' }] } })
    const wrapper = mount(Watchlist, options())
    await flushPromises()
    expect(wrapper.get('input[type=file]').attributes('accept')).toContain('.xlsx')
    expect(wrapper.text()).toContain('导入证券软件自选股')
    expect((wrapper.get('input[type=file]').element as HTMLInputElement).value).toBe('')
    const file = new File(['代码\t名称\n="000001"\t平安银行'], '自选股.txt')
    const input = wrapper.get('input[type=file]')
    Object.defineProperty(input.element, 'files', { value: [file], configurable: true })
    await input.trigger('change')
    await flushPromises()
    expect(mocks.importFile).toHaveBeenCalledTimes(1)
    expect(mocks.importFile).toHaveBeenCalledWith(file)
    expect(wrapper.text()).toContain('新增 2 只')
    expect(wrapper.text()).toContain('北交所股票自动剔除')
    mocks.importFile.mockResolvedValueOnce({ data: { message: '新增 2 只', no_price: 0 } })
    await wrapper.findAll('button').find(button => button.text() === '导入清单')!.trigger('click')
    await flushPromises()
    expect(mocks.importFile).toHaveBeenLastCalledWith(file, false)
    expect(mocks.getItems).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('shows realtime change_pct under current price and vs-added pct after added price with two spaces', async () => {
    mocks.getItems.mockResolvedValue({
      data: {
        accounts: [],
        data: [{
          id: 1,
          ts_code: '600519.SH',
          name: '贵州茅台',
          latest: 1400,
          added_price: 1000,
          added_date: '2026-01-01',
          industry_l1: '食品饮料',
        }],
      },
    })
    mocks.apiGet.mockImplementation((url: string) => {
      if (url === '/api/quotes/realtime') {
        return Promise.resolve({
          data: {
            is_a_trading: true,
            data: { '600519.SH': { price: 1100, prev_close: 1120, change_pct: -1.79 } },
          },
        })
      }
      return Promise.resolve({ data: {} })
    })

    const tableStub = {
      props: ['data'],
      provide() { return { tableData: () => this.data } },
      template: '<div class="el-table-stub"><slot /></div>',
    }
    const colStub = {
      props: ['label', 'prop'],
      inject: ['tableData'],
      template: '<div class="el-col-stub" :data-label="label"><div v-for="(row, i) in tableData()" :key="i"><slot :row="row" /></div></div>',
    }
    const wrapper = mount(Watchlist, {
      global: {
        plugins: [createPinia()],
        directives: { loading: () => {} },
        stubs: {
          'el-autocomplete': true, 'el-input': true, 'el-icon': true, 'el-empty': true, 'el-skeleton': true,
          'StockWorkspaceDrawer': true, 'StockRiskScoreDrawer': true,
          'el-dialog': true, 'el-button': true,
          'el-table': tableStub,
          'el-table-column': colStub,
        },
      },
    })
    await flushPromises()

    const priceCol = wrapper.find('[data-label="现价/涨跌"]')
    expect(priceCol.text()).toContain('¥1100.00')
    expect(priceCol.text()).toContain('-1.79%')

    const addedCol = wrapper.find('[data-label="添加价/日期"]')
    expect(addedCol.find('.added-price-line').text()).toBe('¥1000.00\u00a0\u00a0+10.00%')
    expect(addedCol.text()).toContain('2026-01-01')

    wrapper.unmount()
  })
})
