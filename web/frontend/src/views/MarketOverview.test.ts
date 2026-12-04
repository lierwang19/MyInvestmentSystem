import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { useAccountStore } from '../stores/account'
import { holdingsService } from '../services/holdings'
import MarketOverview from './MarketOverview.vue'

const mocks = vi.hoisted(() => ({ get: vi.fn() }))
vi.mock('../api', () => ({ default: mocks }))
// 按需引入封装模块（utils/echarts）默认导出即 echarts 实例；本测试数据为空不会真正 init 图表
vi.mock('../utils/echarts', () => ({
  default: {
    init: vi.fn(() => ({ setOption: vi.fn(), resize: vi.fn(), dispose: vi.fn() })),
  },
}))
const stubs = {
  'el-icon': true, 'el-empty': true, 'el-tag': { template: '<span><slot/></span>' },
  'el-button': { template: '<button><slot/></button>' },
  'el-popover': { template: '<div class="el-popover-stub"><slot name="reference" /><slot /></div>' },
  'router-link': { props: ['to'], template: '<a :href="typeof to === \'string\' ? to : to?.path"><slot/></a>' },
}
const options = (plugins: object[] = [createPinia()]) => ({ global: { plugins, stubs } })
function respond(data: object) {
  mocks.get.mockImplementation((url: string) => Promise.resolve({ data: { status: 'success', data: url === '/api/market/current' ? data : [] } }))
}
describe('daily overall PB', () => {
  beforeEach(() => {
    holdingsService.invalidateHoldingsCache()
  })

  it('shows both ratios, exact scope, date and data quality warning', async () => {
    respond({ pb: 1.52446, pb_excluding_bank: 1.99775, target_position: 0.6,
      target_position_pct: '60.0%', source: 'market_db_daily_aggregate',
      trade_date: '2026-10-30', all_market: { calculated_count: 5222, target_count: 5222 },
      excluding_bank: { calculated_count: 5180, target_count: 5180 },
      warnings: ['1只使用较旧财报'], formula: '市值合计 ÷ 归母权益合计', signal_usable: true })
    const wrapper = mount(MarketOverview, options()); await flushPromises()
    expect(wrapper.text()).toContain('1.52'); expect(wrapper.text()).toContain('2.00')
    expect(wrapper.text()).toContain('剔除银行后 PB')
    expect(wrapper.text()).toContain('2026-10-30'); expect(wrapper.text()).toContain('5222/5222')
    expect(wrapper.text()).toContain('1只使用较旧财报')
    expect(wrapper.text()).not.toContain('同步数据')
    wrapper.unmount()
  })
  it('renders inline CSI official badges and merges market cap/equity into the date line', async () => {
    respond({ pb: 1.52446, pb_excluding_bank: 1.99775, target_position: 0.6,
      target_position_pct: '60.0%', source: 'market_db_daily_aggregate', signal_usable: true,
      trade_date: '2026-10-30', all_market: { calculated_count: 5222, target_count: 5222,
        market_value: '98640000000000', parent_equity: '58950000000000' },
      excluding_bank: { calculated_count: 5180, target_count: 5180 }, warnings: [],
      formula: '仅沪深A股收盘价×A股总股本之和 ÷ (A股总股本×每股净资产BVPS)之和（大数投资券商导出口径）',
      csindex: { pb: 1.623456, pb_excluding_bank: 2.012345, target_position_pct: '55.0%',
        all_market: { market_value: '97000000000000', parent_equity: '59750000000000' } } })
    const wrapper = mount(MarketOverview, options()); await flushPromises()
    expect(wrapper.findAll('.csindex-num').map((el) => el.text())).toEqual(['1.62', '2.01', '55.0%'])
    expect(wrapper.findAll('.csindex-badge').map((el) => el.text())).toEqual(['中证', '中证', '中证'])
    expect(wrapper.find('.methodology-trigger').exists()).toBe(true)
    expect(wrapper.find('details.methodology-details').exists()).toBe(false)
    const metaText = wrapper.find('.aggregate-meta').text()
    expect(metaText).toContain('收盘日期 2026-10-30')
    expect(metaText).toContain('A股总市值 98.64万亿')
    expect(metaText).toContain('净资产 58.95万亿')
    wrapper.unmount()
  })
  it('hides CSI inline badges when no comparison PB is published', async () => {
    respond({ pb: 1.52446, signal_usable: true, target_position: 0.6, target_position_pct: '60.0%',
      trade_date: '2026-10-30', all_market: { calculated_count: 5222, target_count: 5222 },
      csindex: { pb: null, pb_excluding_bank: null } })
    const wrapper = mount(MarketOverview, options()); await flushPromises()
    expect(wrapper.findAll('.csindex-metric').length).toBe(0)
    expect(wrapper.text()).toContain('1.52') // 主口径不受对照缺失影响
    expect(wrapper.text()).not.toContain('行情数据暂不可用')
    wrapper.unmount()
  })
  it('never generates a buy/sell suggestion from a blocked saved PB', async () => {
    respond({ pb: 1.5, target_position: null, signal_usable: false, warnings: ['输入已更新，等待重算'] })
    const wrapper = mount(MarketOverview, options()); await flushPromises()
    expect(wrapper.text()).toContain('数据待补齐')
    expect(wrapper.text()).not.toContain('可加仓')
    expect(wrapper.text()).not.toContain('适度减仓')
    expect(wrapper.text()).not.toContain('买入区间')
    wrapper.unmount()
  })
  it('explains a blocked aggregate instead of claiming the request failed', async () => {
    respond({ pb: null, status: 'blocked', signal_usable: false, warnings: ['4只价格、股本或归母权益缺失'] })
    const wrapper = mount(MarketOverview, options()); await flushPromises()
    expect(wrapper.text()).toContain('数据待补齐')
    expect(wrapper.text()).toContain('整体 PB 所需数据尚未齐全')
    expect(wrapper.text()).not.toContain('获取失败')
    wrapper.unmount()
  })
  it('keeps the signal and target position while only the ex-bank ratio is pending', async () => {
    respond({ pb: 1.52446, pb_excluding_bank: null, status: 'warning', signal_usable: true,
      target_position: 0.6, target_position_pct: '60.0%', source: 'market_db_daily_aggregate',
      trade_date: '2026-10-30', all_market: { calculated_count: 5222, target_count: 5222 },
      excluding_bank: { calculated_count: 5221, target_count: 5222 },
      warnings: ['1只银行分类待补齐，剔银行PB暂停发布'], unknown_industry_codes: ['688613.SH'],
      formula: '市值合计 ÷ 归母权益合计' })
    const wrapper = mount(MarketOverview, options()); await flushPromises()
    expect(wrapper.text()).toContain('1.52')
    expect(wrapper.text()).toContain('60.0%')
    expect(wrapper.text()).toContain('买入区间')
    expect(wrapper.text()).not.toContain('数据待补齐')
    wrapper.unmount()
  })
  it('lists the offending codes behind a data quality warning', async () => {
    respond({ pb: 1.5, status: 'warning', signal_usable: true, target_position: 0.6,
      target_position_pct: '60.0%', trade_date: '2026-10-30',
      warnings: ['6只使用较旧财报，未静默剔除'],
      stale_financial_codes: ['688613.SH', '688614.SH', '688615.SH', '688616.SH', '688617.SH', '688618.SH'] })
    const wrapper = mount(MarketOverview, options()); await flushPromises()
    expect(wrapper.text()).toContain('6只使用较旧财报，未静默剔除（688613.SH、688614.SH、688615.SH、688616.SH、688617.SH）')
    expect(wrapper.text()).not.toContain('688618')
    wrapper.unmount()
  })
  it('counts only live holdings and trusts backend totals', async () => {
    const pinia = createPinia()
    useAccountStore(pinia).currentAccountId = 'acct-1'
    mocks.get.mockImplementation((url: string) => Promise.resolve({ data: url === '/api/market/current'
      ? { status: 'success', data: { pb: 1.6, signal_usable: true, target_position: 0.7, target_position_pct: '70.0%' } }
      : url.startsWith('/api/analysis/holdings')
        ? { status: 'success', holdings: [{ quantity: 0, market_value: 120, total_cost: 100 },
            { quantity: 300, market_value: 500, total_cost: 400 }],
            total_market_value: 620, cash_balance: 380, total_assets: 1000,
            industry_stats: [], industry_l1_stats: [] }
        : { status: 'error', message: 'stub' } }))
    const wrapper = mount(MarketOverview, options([pinia])); await flushPromises()
    expect(wrapper.text()).toContain('1 只')
    expect(wrapper.text()).not.toContain('2 只')
    expect(wrapper.text()).toContain('62.0%')
    expect(wrapper.find('.health-card').text()).not.toContain('总资产')
    wrapper.unmount()
  })
  it('groups industry chips into over/mid/low tiers with correct membership', async () => {
    const pinia = createPinia()
    useAccountStore(pinia).currentAccountId = 'acct-1'
    mocks.get.mockImplementation((url: string) => Promise.resolve({ data: url === '/api/market/current'
      ? { status: 'success', data: { pb: null } }
      : url.startsWith('/api/analysis/holdings')
        ? { status: 'success', holdings: [{ quantity: 100, market_value: 620, total_cost: 400 }],
            total_market_value: 620, cash_balance: 380, total_assets: 1000,
            industry_stats: [], industry_l1_stats: [
              { industry: '煤炭', actual_weight: 0.012 },
              { industry: '电子', actual_weight: 0.05 },
              { industry: '银行', actual_weight: 0.081 },
              { industry: '食品饮料', actual_weight: 0.03 },
              { industry: '医药生物', actual_weight: 0.042 },
            ] }
        : { status: 'error', message: 'stub' } }))
    const wrapper = mount(MarketOverview, options([pinia])); await flushPromises()
    const groups = wrapper.findAll('.industry-group')
    expect(groups.length).toBe(3)
    expect(groups[0].find('.industry-group-label').text()).toContain('超配 >5% (1)')
    expect(groups[1].find('.industry-group-label').text()).toContain('适中 3–5% (2)')
    expect(groups[2].find('.industry-group-label').text()).toContain('低配 ≤3% (2)')
    // 组内按占比降序，边界值 0.05 归入适中、0.03 归入低配
    expect(groups[0].findAll('.chip-name').map((n) => n.text())).toEqual(['银行'])
    expect(groups[1].findAll('.chip-name').map((n) => n.text())).toEqual(['电子', '医药生物'])
    expect(groups[2].findAll('.chip-name').map((n) => n.text())).toEqual(['食品饮料', '煤炭'])
    expect(groups[0].findAll('.industry-chip.ind-red').length).toBe(1)
    expect(groups[1].findAll('.industry-chip.ind-orange').length).toBe(2)
    expect(groups[2].findAll('.industry-chip.ind-green').length).toBe(2)
    expect(groups[0].find('.chip-pct').text()).toBe('8.1%')
    wrapper.unmount()
  })
  it('requests full monthly history and renders range/metric toggles', async () => {
    mocks.get.mockImplementation((url: string) => {
      if (url === '/api/market/monthly') {
        return Promise.resolve({
          data: {
            status: 'success',
            caliber_split_month: '2026-11',
            data: [
              { year_month: '2020-03', total_mv_high: 53.09, total_mv_low: 53.09, pb_high: 1.475, pb_low: 1.475, pb_close: 1.475, net_assets: 36.0, caliber: 'legacy_monthly' },
              { year_month: '2026-11', total_mv_high: 98.64, total_mv_low: 95.69, pb_high: 1.673, pb_low: 1.623, pb_close: 1.64, net_assets: 58.95, caliber: 'daily_aggregate' },
            ],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    const wrapper = mount(MarketOverview, options()); await flushPromises()
    expect(mocks.get).toHaveBeenCalledWith('/api/market/monthly', { params: { years: 0 } })
    expect(wrapper.text()).toContain('市场总市值与估值走势')
    expect(wrapper.text()).toContain('总市值')
    expect(wrapper.text()).toContain('整体 PB')
    expect(wrapper.text()).toContain('近24月')
    expect(wrapper.text()).toContain('近5年')
    expect(wrapper.text()).toContain('全部')
    wrapper.unmount()
  })

  it('renders 今日操作建议 overview for current account and links to /strategy/signals', async () => {
    const pinia = createPinia()
    const store = useAccountStore(pinia)
    store.accounts = [{ id: 'acct-1', name: 'A-01' }]
    store.currentAccountId = 'acct-1'
    mocks.get.mockImplementation((url: string) => {
      if (url === '/api/market/current') {
        return Promise.resolve({ data: { status: 'success', data: { pb: 1.55, signal_usable: true, target_position: 0.7, target_position_pct: '70.0%' } } })
      }
      if (url.startsWith('/api/strategy/inspect/acct-1')) {
        return Promise.resolve({
          data: {
            status: 'success',
            inspected_at: '2026-11-26 17:10:00',
            account_id: 'acct-1',
            overview: {
              market_pb: 1.55,
              market_pb_stale: false,
              market_halted: false,
              cash_balance: 180000,
              deployable_cash: 120000,
            },
            sell_candidates: [{ ts_code: '600036.SH', name: '招商银行', estimated_amount: 15000 }],
            add_candidates: [{ ts_code: '601398.SH', name: '工商银行', estimated_amount: 8000 }],
            new_buy_candidates: [{ ts_code: '000001.SZ', name: '平安银行', estimated_amount: 12000 }],
            overweight_industries: [{ industry_l1: '银行', actual_pct: 8.5 }],
            frozen_holdings: [{ ts_code: '000002.SZ', name: '万科A' }],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    const wrapper = mount(MarketOverview, options([pinia]))
    await flushPromises()

    expect(wrapper.text()).toContain('今日操作建议')
    expect(wrapper.text()).not.toContain('今日行动建议')
    expect(wrapper.text()).toContain('A-01')
    expect(wrapper.text()).toContain('回笼 ¥1.50万')
    expect(wrapper.text()).toContain('拟补 ¥8,000')
    expect(wrapper.text()).toContain('拟建 ¥1.20万')
    expect(wrapper.text()).toContain('招商银行')
    expect(wrapper.text()).toContain('工商银行')
    expect(wrapper.text()).toContain('平安银行')
    expect(wrapper.text()).toContain('银行')
    const links = wrapper.findAll('a[href="/strategy/signals"]')
    expect(links.length).toBeGreaterThanOrEqual(5)
    wrapper.unmount()
  })
})
