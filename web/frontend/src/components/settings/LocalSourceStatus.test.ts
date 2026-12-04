import { beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import LocalSourceStatus from './LocalSourceStatus.vue'

const mocks = vi.hoisted(() => ({ get: vi.fn() }))
vi.mock('../../api', () => ({ default: mocks }))

describe('actual production source status', () => {
  beforeEach(() => vi.resetAllMocks())
  it('distinguishes current PB from retained historical valuation and scoring ETL', async () => {
    mocks.get.mockResolvedValue({data:{status:'success',data:{enabled:true,ready:true,current_pb_enabled:true}}})
    const wrapper=mount(LocalSourceStatus)
    await flushPromises()
    expect(wrapper.text()).toContain('持仓评分及目标仓位同步重算')
    expect(wrapper.text()).toContain('PE、全市场估值和评分入库仍沿用原流程')
    expect(wrapper.text()).not.toContain('PB、PE、全市场估值和评分入库仍沿用原数据流程')
    wrapper.unmount()
  })
  it('shows accepted daily scope and retained valuation sources', async () => {
    mocks.get.mockResolvedValue({ data: { status: 'success', data: { enabled: true, ready: true, as_of: '2026-10-27', backup_ready: false } } })
    const wrapper = mount(LocalSourceStatus)
    await flushPromises()
    expect(wrapper.text()).toContain('本地行情已启用')
    expect(wrapper.text()).toContain('2026-10-27')
    expect(wrapper.text()).toContain('尚无通过验收的数据')
    expect(wrapper.text()).toContain('PB、PE、全市场估值和评分入库仍沿用原数据流程')
    wrapper.unmount()
  })
  it('never labels a failed status request as a successful rollback', async () => {
    mocks.get.mockRejectedValue(new Error('offline'))
    const wrapper = mount(LocalSourceStatus)
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('当前来源尚未确认')
    expect(wrapper.text()).not.toContain('当前使用原行情数据源')
    wrapper.unmount()
  })
  it('distinguishes a genuine disabled configuration', async () => {
    mocks.get.mockResolvedValue({ data: { status: 'success', data: { enabled: false } } })
    const wrapper = mount(LocalSourceStatus)
    await flushPromises()
    expect(wrapper.text()).toContain('当前使用原行情数据源')
    wrapper.unmount()
  })
})
