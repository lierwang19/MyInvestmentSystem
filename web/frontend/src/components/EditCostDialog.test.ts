import { beforeEach, describe, expect, it, vi } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import EditCostDialog from './EditCostDialog.vue'
import { useAccountStore } from '../stores/account'

const mocks = vi.hoisted(() => ({
  put: vi.fn(),
}))

vi.mock('../api', () => ({ default: mocks }))
vi.mock('element-plus', () => ({
  ElMessage: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}))

function mountDialog(stock: any) {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAccountStore().switchAccount('acc1')
  return mount(EditCostDialog, {
    props: {
      visible: false,
      stock,
    },
    global: {
      plugins: [pinia],
      stubs: {
        StockSearch: true,
        'el-dialog': { template: '<div><slot /><slot name="footer" /></div>' },
        'el-form': { template: '<form><slot /></form>' },
        'el-form-item': { template: '<div><slot /></div>' },
        'el-input': true,
        'el-input-number': true,
        'el-divider': true,
        'el-button': { template: '<button><slot /></button>' },
      },
    },
  })
}

describe('EditCostDialog precision', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('preserves 3rd decimal place in total_cost when editing cost_price and submits exact payload', async () => {
    mocks.put.mockResolvedValue({ data: { status: 'success' } })
    const wrapper = mountDialog({
      ts_code: '000001.SZ',
      name: '平安银行',
      quantity: 10,
      cost: 1.0,
      total_cost: 10.0,
    })
    await wrapper.setProps({ visible: true })
    await flushPromises()
    const vm = wrapper.vm as any

    vm.form.quantity = 10
    vm.form.cost_price = 0.0004
    vm.onPriceChange()
    await flushPromises()

    expect(vm.form.total_cost).toBe(0.004)
    expect(wrapper.text()).toContain('0.004')

    await vm.handleSubmit()
    expect(mocks.put).toHaveBeenCalledWith('/api/holdings/acc1/000001.SZ/cost', {
      cost_price: 0.0004,
      total_cost: 0.004,
      quantity: 10,
    })
    wrapper.unmount()
  })

  it('preserves existing 0.004 total_cost when only quantity changes (200 -> 201) despite displayed cost=0.0000', async () => {
    mocks.put.mockResolvedValue({ data: { status: 'success' } })
    const wrapper = mountDialog({
      ts_code: '000001.SZ',
      name: '平安银行',
      quantity: 200,
      cost: 0.0,
      total_cost: 0.004,
    })
    await wrapper.setProps({ visible: true })
    await flushPromises()
    const vm = wrapper.vm as any

    vm.form.quantity = 201
    vm.onQtyChange()
    await flushPromises()

    expect(vm.form.total_cost).toBe(0.004)
    expect(wrapper.text()).toContain('0.004')

    await vm.handleSubmit()
    expect(mocks.put).toHaveBeenCalledWith('/api/holdings/acc1/000001.SZ/cost', {
      cost_price: 0,
      total_cost: 0.004,
      quantity: 201,
    })
    wrapper.unmount()
  })

  it('preserves exact unit cost when quantity passes through 0 (200 -> 0 -> 201)', async () => {
    mocks.put.mockResolvedValue({ data: { status: 'success' } })
    const wrapper = mountDialog({
      ts_code: '000001.SZ',
      name: '平安银行',
      quantity: 200,
      cost: 0.0,
      total_cost: 0.004,
    })
    await wrapper.setProps({ visible: true })
    await flushPromises()
    const vm = wrapper.vm as any

    vm.form.quantity = 0
    vm.onQtyChange()
    await flushPromises()
    expect(vm.form.total_cost).toBe(0)

    vm.form.quantity = 201
    vm.onQtyChange()
    await flushPromises()
    expect(vm.form.total_cost).toBe(0.004)
    expect(wrapper.text()).toContain('0.004')

    await vm.handleSubmit()
    expect(mocks.put).toHaveBeenCalledWith('/api/holdings/acc1/000001.SZ/cost', {
      cost_price: 0,
      total_cost: 0.004,
      quantity: 201,
    })
    wrapper.unmount()
  })
})
