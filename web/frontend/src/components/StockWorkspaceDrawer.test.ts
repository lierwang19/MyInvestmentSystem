import { describe, expect, it, vi } from 'vitest'
import { shallowMount } from '@vue/test-utils'
import { createPinia } from 'pinia'
import StockWorkspaceDrawer from './StockWorkspaceDrawer.vue'

vi.mock('../utils/echarts', () => ({ default: { init: vi.fn() } }))

describe('StockWorkspaceDrawer current valuation', () => {
  it('keeps missing current valuation unknown even when historical values are available', async () => {
    const wrapper = shallowMount(StockWorkspaceDrawer, {
      props: { visible: false, stock: { ts_code: '600519.SH', name: '示例', pb: null, pe_ttm: null, pe_is_loss: true } },
      global: { plugins: [createPinia()] },
    })
    const vm = wrapper.vm as any
    vm.valuationData = [{ date: '2026-10-01', pb: 2.2, pe: 11 }]
    expect(vm.effectivePb).toBe(null)
    expect(vm.effectivePe).toBe(null)
    await wrapper.setProps({ stock: { ts_code: '600519.SH', name: '示例', pb: 1.4, pe_ttm: -9.5, pe_is_loss: true } })
    expect(vm.effectivePb).toBe(1.4)
    expect(vm.effectivePe).toBe(-9.5)
    wrapper.unmount()
  })
})
