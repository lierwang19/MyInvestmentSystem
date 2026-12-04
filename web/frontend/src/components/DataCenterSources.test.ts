import { describe, it, expect, vi, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import DataCenterSources from './DataCenterSources.vue'
const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
const messages = vi.hoisted(() => ({ success: vi.fn(), warning: vi.fn(), error: vi.fn() }))
vi.mock('../api', () => ({ default: mocks }))
vi.mock('element-plus', () => ({ ElMessage: messages }))
const sample = () => ({ ready: false, expected_date: '2026-10-27', providers: [{ id: 'official', name: '通达信官网', role: '主通道' }], channels: {}, publications: [], jobs: [], windows_ready: false, risk_data_missing: true })
const options = { global: { directives: { loading: () => {} }, stubs: { 'el-alert': { props: ['title'], template: '<div>{{ title }}</div>' }, 'el-button': { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' }, 'el-tag': { template: '<span><slot /></span>' }, 'el-table': true, 'el-table-column': true } } }
afterEach(() => { vi.resetAllMocks() })
describe('canonical data center', () => {
  it('does not claim valuation readiness when no snapshot exists', async () => {
    mocks.get.mockResolvedValue({ data: { data: { ...sample(), risk_data_missing: false } } })
    const wrapper = mount(DataCenterSources, options)
    await flushPromises()
    expect(wrapper.text()).toContain('待计算')
    expect(wrapper.text()).not.toContain('口径正常')
    wrapper.unmount()
  })
  it('does not report an already running scan as a completed refresh', async () => {
    mocks.get.mockResolvedValue({ data: { data: sample() } })
    mocks.post.mockResolvedValue({ data: { status: 'running', message: '扫描正在进行中' } })
    const wrapper = mount(DataCenterSources, options)
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === '刷新风险库')!.trigger('click')
    await flushPromises()
    expect(messages.success).not.toHaveBeenCalled()
    expect(messages.warning).toHaveBeenCalledWith('扫描正在进行中')
    wrapper.unmount()
  })
  it('shows stale publication and unavailable backup without claiming complete coverage', async () => {
    mocks.get.mockResolvedValue({ data: { data: sample() } })
    const wrapper = mount(DataCenterSources, options)
    await flushPromises()
    expect(wrapper.text()).toContain('data/market.db')
    expect(wrapper.text()).toContain('正式库尚未发布')
    expect(wrapper.text()).toContain('未就绪')
    expect(wrapper.text()).toContain('风险数据缺失')
    wrapper.unmount()
  })
  it('disables collection buttons while a durable job is queued', async () => {
    mocks.get.mockResolvedValue({ data: { data: { ...sample(), jobs: [{ status: 'queued' }] } } })
    const wrapper = mount(DataCenterSources, options)
    await flushPromises()
    expect(wrapper.findAll('button').filter(button => button.attributes('disabled') !== undefined).length).toBeGreaterThan(0)
    wrapper.unmount()
  })
  it('shows risk_flags coverage count and unified plain integer counts without commas', async () => {
    mocks.get.mockResolvedValue({
      data: {
        data: {
          ...sample(),
          ready: true,
          expected_date: '2026-11-24',
          risk_data_missing: false,
          risk_data: { missing: false, source: 'user_data.db:risk_flags', count: 5245 },
          raw_coverage: {
            latest_date: '2026-11-24',
            traded_count: 5219,
            universe_total: 5245,
            latest_traded_count: 5219,
            suspended_count: 5,
            unmatched_count: 21,
            missing_count: 0,
          },
          financial: {
            fresh: true,
            periods: [{ source_key: '20260930', count: 5223 }],
            coverage: { period: '20260930', total: 5245, covered: 5223, missing: 0, stale: 1, unmatched: 21, missing_samples: [], stale_samples: ['688613.SH'] },
          },
          valuation: {
            latest_date: '2026-11-24',
            fresh: true,
            total: 5245,
            pb_count: 5218,
            pe_count: 5218,
            pb_positive_count: 5160,
            pb_negative_count: 58,
            pe_positive_count: 3560,
            pe_negative_count: 1658,
            pe_loss_count: 1658,
            uncomputed_count: 27,
            market_pb_date: '2026-11-24',
          },
        },
      },
    })
    mocks.post.mockResolvedValue({ data: { status: 'success', message: '全市场风险扫描完成：5245 只' } })
    const wrapper = mount(DataCenterSources, options)
    await flushPromises()
    expect(wrapper.text()).not.toContain('风险数据缺失')
    expect(wrapper.text()).toContain('风险库 5245 只')
    expect(wrapper.text()).toContain('刷新风险库')
    expect(wrapper.text()).toContain('2026年三季报')
    expect(wrapper.text()).toContain('全市场 5245 只')
    expect(wrapper.text()).toContain('当日成交 5219 只')
    expect(wrapper.text()).toContain('停牌 5 只')
    expect(wrapper.text()).toContain('未匹配 21 只')
    expect(wrapper.text()).toContain('5223/5245 只')
    expect(wrapper.text()).toContain('旧期 1 只')
    expect(wrapper.text()).toContain('已算 PB 5218 只（正 5160 / 负 58）')
    expect(wrapper.text()).toContain('已算 PE 5218 只（正 3560 / 负 1658）')
    expect(wrapper.text()).toContain('停牌/旧报/未匹配 27 只暂不计算')
    expect(wrapper.text()).not.toContain('5,245')
    expect(wrapper.text()).not.toContain('5,219')
    const refreshRiskBtn = wrapper.findAll('button').find(b => b.text().includes('刷新风险库'))
    expect(refreshRiskBtn).toBeTruthy()
    await refreshRiskBtn!.trigger('click')
    await flushPromises()
    expect(mocks.post).toHaveBeenCalledWith(
      '/api/analysis/risk-flags/scan?source=tdx&pool_only=false',
      null,
      { timeout: 300000 },
    )
    wrapper.unmount()
  })
})
