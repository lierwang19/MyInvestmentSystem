import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, h } from 'vue'

const { mockApi, mockElMessage, mockElMessageBox } = vi.hoisted(() => ({
  mockApi: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    delete: vi.fn(),
  },
  mockElMessage: {
    success: vi.fn(),
    warning: vi.fn(),
    error: vi.fn(),
    info: vi.fn(),
  },
  mockElMessageBox: {
    confirm: vi.fn(),
  },
}))

vi.mock('../api', () => ({
  default: mockApi,
  userMessage: (err: any, fallback: string) => err?.response?.data?.detail || fallback,
}))

vi.mock('element-plus', () => {
  const ElMsg = Object.assign(vi.fn(), mockElMessage)
  return {
    ElMessage: ElMsg,
    ElMessageBox: mockElMessageBox,
  }
})

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn() }),
  useRoute: () => ({ query: {}, params: {} }),
}))

import { useAccountStore } from '../stores/account'
import NewBuyDialog from '../components/NewBuyDialog.vue'
import ScreenshotImportDialog from '../components/ScreenshotImportDialog.vue'
import AccountManagement from '../views/AccountManagement.vue'
import StockWorkspaceDrawer from '../components/StockWorkspaceDrawer.vue'

function deferred<T = any>() {
  let resolve!: (v: T) => void
  let reject!: (e: any) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const elStubs = {
  'el-dialog': defineComponent({
    props: ['modelValue'],
    emits: ['update:modelValue', 'close'],
    setup(props, { slots }) {
      return () => (props.modelValue ? h('div', { class: 'el-dialog-stub' }, [slots.header?.(), slots.default?.(), slots.footer?.()]) : null)
    },
  }),
  'el-drawer': defineComponent({
    props: ['modelValue'],
    emits: ['update:modelValue'],
    setup(props, { slots }) {
      return () => (props.modelValue ? h('div', { class: 'el-drawer-stub' }, [slots.header?.(), slots.default?.()]) : null)
    },
  }),
  'el-form': defineComponent({ setup(_, { slots }) { return () => h('form', slots.default?.()) } }),
  'el-form-item': defineComponent({ props: ['label'], setup(props, { slots }) { return () => h('div', [h('label', props.label), slots.default?.()]) } }),
  'el-input': defineComponent({ props: ['modelValue'], emits: ['update:modelValue'], template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />' }),
  'el-input-number': defineComponent({ props: ['modelValue'], emits: ['update:modelValue'], template: '<input type="number" :value="modelValue" @input="$emit(\'update:modelValue\', Number($event.target.value))" />' }),
  'el-select': defineComponent({ props: ['modelValue'], setup(_, { slots }) { return () => h('div', slots.default?.()) } }),
  'el-option': true,
  'el-autocomplete': defineComponent({ props: ['modelValue'], emits: ['update:modelValue'], template: '<input :value="modelValue" @input="$emit(\'update:modelValue\', $event.target.value)" />' }),
  'el-date-picker': defineComponent({ props: ['modelValue'], emits: ['update:modelValue'], template: '<input :value="modelValue" />' }),
  'el-button': defineComponent({
    props: ['disabled', 'loading'],
    emits: ['click'],
    setup(props, { slots, emit }) {
      return () => h('button', { disabled: props.disabled, onClick: () => emit('click') }, slots.default?.())
    },
  }),
  'el-table': defineComponent({ setup(_, { slots }) { return () => h('div', slots.default?.()) } }),
  'el-table-column': true,
  'el-tag': defineComponent({ setup(_, { slots }) { return () => h('span', slots.default?.()) } }),
  'el-tooltip': defineComponent({ setup(_, { slots }) { return () => h('div', slots.default?.()) } }),
  'el-alert': true,
  'el-tabs': defineComponent({ setup(_, { slots }) { return () => h('div', slots.default?.()) } }),
  'el-tab-pane': defineComponent({ setup(_, { slots }) { return () => h('div', slots.default?.()) } }),
  'el-upload': true,
  'el-radio-group': defineComponent({ setup(_, { slots }) { return () => h('div', slots.default?.()) } }),
  'el-radio-button': true,
  'el-checkbox': true,
  'el-text': defineComponent({ setup(_, { slots }) { return () => h('span', slots.default?.()) } }),
  Teleport: defineComponent({ setup(_, { slots }) { return () => h('div', slots.default?.()) } }),
  TradeDialog: true,
  AiDiagnosisPanel: true,
  MarkdownViewer: true,
  EmptyState: true,
}

describe('Wave 5 Batch 5A regressions', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    sessionStorage.clear()
    setActivePinia(createPinia())
  })

  it('useAccountStore rejects stale out-of-order fetchAccounts responses', async () => {
    const store = useAccountStore()
    const d1 = deferred<any>()
    const d2 = deferred<any>()
    mockApi.get.mockReturnValueOnce(d1.promise).mockReturnValueOnce(d2.promise)

    const p1 = store.fetchAccounts()
    const p2 = store.fetchAccounts()

    d2.resolve({ data: { status: 'success', data: [{ id: 'acc_new', name: 'New' }] } })
    await p2
    expect(store.accounts.map((a) => a.id)).toEqual(['acc_new'])
    expect(store.currentAccountId).toBe('acc_new')

    // Stale first response resolves AFTER newer response — must NOT overwrite
    d1.resolve({ data: { status: 'success', data: [{ id: 'acc_old', name: 'Old' }] } })
    await p1
    expect(store.accounts.map((a) => a.id)).toEqual(['acc_new'])
    expect(store.currentAccountId).toBe('acc_new')
  })

  it('ScreenshotImportDialog closes immediately and clears state on completed import', async () => {
    const emitSpy = vi.fn()
    mockApi.get.mockResolvedValue({ data: { status: 'success', data: [] } })
    const wrapper = mount(ScreenshotImportDialog, {
      props: {
        visible: true,
        'onUpdate:visible': emitSpy,
      },
      global: {
        stubs: {
          ...elStubs,
          ScreenshotImportPanel: defineComponent({
            name: 'ScreenshotImportPanel',
            emits: ['cancel', 'completed', 'success'],
            setup(_, { emit, expose }) {
              const resetUpload = vi.fn()
              expose({ parsing: false, importing: false, selectedAccountId: '', resetUpload })
              return () => h('button', { class: 'trigger-complete', onClick: () => emit('completed') }, 'done')
            },
          }),
        },
      },
    })

    await wrapper.find('.trigger-complete').trigger('click')
    expect(emitSpy).toHaveBeenCalledWith(false)
  })

  it('AccountManagement 409 conflict refreshes server baseline while preserving user draft and succeeds on retry', async () => {
    const store = useAccountStore()
    store.accounts = [{ id: 'acc_1', name: '主力', broker_id: 1, cash_balance: 1000, reserve_cash: 200 }] as any
    store.currentAccountId = 'acc_1'

    let currentServerCash = 1500
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [{ id: 'acc_1', name: '主力', broker_id: 1, cash_balance: currentServerCash, reserve_cash: 200 }],
          },
        })
      }
      if (url === '/api/brokers') {
        return Promise.resolve({
          data: { status: 'success', data: [{ id: 1, name: '华泰', commission_rate: 0.0003, min_commission: 5, stamp_tax_rate: 0.001 }] },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    mockApi.put
      .mockRejectedValueOnce({
        response: {
          status: 409,
          data: {
            detail: {
              code: 'ACCOUNT_BALANCE_CONFLICT',
              message: '可用资金已被其他操作更新',
              current_cash_balance: 1500,
              current_reserve_cash: 200,
            },
          },
        },
      })
      .mockResolvedValueOnce({ data: { status: 'success' } })

    const wrapper = mount(AccountManagement, { global: { stubs: elStubs } })
    await flushPromises()

    const vm = wrapper.vm as any
    vm.editAccount({ id: 'acc_1', name: '主力', broker_id: 1, cash_balance: 1000, reserve_cash: 200, remarks: '' })
    await flushPromises()
    vm.form.cash_balance = 3000

    await vm.saveAccount()
    await flushPromises()

    // User draft preserved, snapshot updated to server baseline 1500, conflict banner displayed
    expect(vm.form.cash_balance).toBe(3000)
    expect(vm.editSnapshot.cash_balance).toBe(1500)
    expect(vm.conflictState).toBeTruthy()
    expect(vm.dialogVisible).toBe(true)

    //Retry immediately sends expected_cash_balance=1500 and succeeds
    await vm.saveAccount()
    await flushPromises()
    expect(mockApi.put).toHaveBeenLastCalledWith(
      '/api/accounts-db/acc_1',
      expect.objectContaining({ cash_balance: 3000, expected_cash_balance: 1500 })
    )
    expect(vm.dialogVisible).toBe(false)
  })

  it('AccountManagement 409 syncs unedited cash_balance when both balances changed concurrently and user only edited reserve_cash', async () => {
    const store = useAccountStore()
    store.accounts = [{ id: 'acc_2', name: '副账户', broker_id: 1, cash_balance: 1000, reserve_cash: 200 }] as any
    store.currentAccountId = 'acc_2'

    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [{ id: 'acc_2', name: '副账户', broker_id: 1, cash_balance: 1800, reserve_cash: 350 }],
          },
        })
      }
      if (url === '/api/brokers') {
        return Promise.resolve({
          data: { status: 'success', data: [{ id: 1, name: '华泰', commission_rate: 0.0003, min_commission: 5, stamp_tax_rate: 0.001 }] },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    mockApi.put
      .mockRejectedValueOnce({
        response: {
          status: 409,
          data: {
            detail: {
              code: 'ACCOUNT_BALANCE_CONFLICT',
              message: '场外备用金已被其他操作更新',
              current_cash_balance: 1800,
              current_reserve_cash: 350,
            },
          },
        },
      })
      .mockResolvedValueOnce({ data: { status: 'success' } })

    const wrapper = mount(AccountManagement, { global: { stubs: elStubs } })
    await flushPromises()
    const vm = wrapper.vm as any
    vm.editAccount({ id: 'acc_2', name: '副账户', broker_id: 1, cash_balance: 1000, reserve_cash: 200, remarks: '' })
    await flushPromises()
    // 用户只修改 reserve_cash，未碰 cash_balance
    vm.form.reserve_cash = 500
    await vm.saveAccount()
    await flushPromises()

    // 未编辑的 cash_balance 必须同步为服务端新值 1800，而用户草稿 reserve_cash=500 保留
    expect(vm.form.cash_balance).toBe(1800)
    expect(vm.form.reserve_cash).toBe(500)
    expect(vm.editSnapshot.reserve_cash).toBe(350)

    await vm.saveAccount()
    await flushPromises()
    const lastPutPayload = mockApi.put.mock.calls.at(-1)![1]
    expect(lastPutPayload.reserve_cash).toBe(500)
    expect(lastPutPayload.expected_reserve_cash).toBe(350)
    expect(lastPutPayload.cash_balance).toBeUndefined()
    // 已有账户未修改的 name / broker_id / remarks 不得在重试中发送，防止覆盖并发修改的券商！
    expect(lastPutPayload.broker_id).toBeUndefined()
    expect(lastPutPayload.name).toBeUndefined()
    expect(lastPutPayload.remarks).toBeUndefined()
  })

  it('AccountManagement 409 isolates async refresh across session switch, preserves in-flight input, and syncs broker_id', async () => {
    const store = useAccountStore()
    store.accounts = [
      { id: 'acc_a', name: '账户A', broker_id: 1, cash_balance: 1000, reserve_cash: 200, remarks: 'old' },
      { id: 'acc_b', name: '账户B', broker_id: 2, cash_balance: 5000, reserve_cash: 600, remarks: 'B' },
    ] as any
    store.currentAccountId = 'acc_a'

    const refreshD = deferred<any>()
    let getCount = 0
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        getCount++
        if (getCount === 1) {
          return Promise.resolve({ data: { status: 'success', data: store.accounts } })
        }
        return refreshD.promise
      }
      if (url === '/api/brokers') {
        return Promise.resolve({ data: { status: 'success', data: [{ id: 1, name: 'B1' }, { id: 2, name: 'B2' }] } })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    mockApi.put.mockRejectedValueOnce({
      response: {
        status: 409,
        data: { detail: { code: 'ACCOUNT_BALANCE_CONFLICT', message: '冲突', current_broker_id: 2, current_cash_balance: 1800, current_reserve_cash: 200 } },
      },
    })

    const wrapper = mount(AccountManagement, { global: { stubs: elStubs } })
    await flushPromises()
    const vm = wrapper.vm as any

    // 1) 编辑 A 时发生 409，在刷新等待期间用户又打开了账户 B -> A 的异步刷新不得覆盖 B 的表单或弹窗状态
    vm.editAccount(store.accounts[0])
    await flushPromises()
    vm.form.reserve_cash = 999
    vm.markFieldDirty('reserve_cash')
    const pSave = vm.saveAccount()
    await flushPromises()

    vm.editAccount(store.accounts[1])
    refreshD.resolve({
      data: {
        status: 'success',
        data: [
          { id: 'acc_a', name: '账户A', broker_id: 2, cash_balance: 1800, reserve_cash: 200, remarks: 'old' },
          { id: 'acc_b', name: '账户B', broker_id: 2, cash_balance: 5000, reserve_cash: 600, remarks: 'B' },
        ],
      },
    })
    await pSave
    await flushPromises()
    expect(vm.form.id).toBe('acc_b')
    expect(vm.form.cash_balance).toBe(5000)
    expect(vm.conflictState).toBeNull()

    // 2) 同一弹窗等待刷新期间用户修改 cash_balance -> 该输入必须保留而不被 server 值覆盖，且未改的 broker_id 同步为 2
    const refreshD2 = deferred<any>()
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') return refreshD2.promise
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    mockApi.put.mockRejectedValueOnce({
      response: {
        status: 409,
        data: { detail: { code: 'ACCOUNT_BALANCE_CONFLICT', message: '冲突2', current_broker_id: 2, current_cash_balance: 1800, current_reserve_cash: 300 } },
      },
    })
    vm.editAccount({ id: 'acc_a', name: '账户A', broker_id: 1, cash_balance: 1000, reserve_cash: 200, remarks: 'old' })
    vm.form.reserve_cash = 777
    vm.markFieldDirty('reserve_cash')
    const pSave2 = vm.saveAccount()
    await flushPromises()
    // 用户在异步刷新期间继续输入 cash_balance=4444
    vm.form.cash_balance = 4444
    vm.markFieldDirty('cash_balance')
    refreshD2.resolve({
      data: {
        status: 'success',
        data: [{ id: 'acc_a', name: '账户A', broker_id: 2, cash_balance: 1800, reserve_cash: 300, remarks: 'old' }],
      },
    })
    await pSave2
    await flushPromises()
    expect(vm.form.cash_balance).toBe(4444)
    expect(vm.form.reserve_cash).toBe(777)
    expect(vm.form.broker_id).toBe(2)

    // 3) 关闭重开其他账户时，即使旧保存请求仍在途（savingSession 指向旧会话），B 的保存按钮立即可用且通过真实 DOM click 提交
    const saveD = deferred<any>()
    mockApi.put.mockReturnValueOnce(saveD.promise).mockResolvedValueOnce({ data: { status: 'success' } })
    vm.editAccount({ id: 'acc_a', name: '账户A', broker_id: null, cash_balance: 1000, reserve_cash: 200, remarks: '' })
    await flushPromises()
    vm.form.broker_id = 2
    vm.markFieldDirty('broker_id')
    const saveBtn = wrapper.findAll('button').find((b) => b.text().includes('保存修改'))!
    await saveBtn.trigger('click')
    expect(vm.saving).toBe(true)
    expect(mockApi.put.mock.calls.at(-1)![1]).toEqual(
      expect.objectContaining({ broker_id: 2, expected_broker_id: null })
    )

    // 在 A 保存请求未返回时切到账户 B -> B 的 saving 必须为 false，且通过真实按钮点击能成功提交
    vm.editAccount({ id: 'acc_b', name: '账户B', broker_id: 1, cash_balance: 5000, reserve_cash: 600, remarks: 'B' })
    await flushPromises()
    expect(vm.saving).toBe(false)
    vm.form.reserve_cash = 650
    vm.markFieldDirty('reserve_cash')
    const saveBtnB = wrapper.findAll('button').find((b) => b.text().includes('保存修改'))!
    expect(saveBtnB.attributes('disabled')).toBeUndefined()
    await saveBtnB.trigger('click')
    await flushPromises()
    expect(mockApi.put.mock.calls.at(-1)![0]).toBe('/api/accounts-db/acc_b')

    // 旧请求 A 返回失败也不得卡住新会话状态
    saveD.reject(new Error('late A fail'))
    await flushPromises()
    expect(vm.saving).toBe(false)

    // 4) 409 后刷新列表失败时，必须严格采用 409 响应本身的新基线（不能回退到旧列表值）
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') return Promise.reject(new Error('list refresh down'))
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    mockApi.put.mockRejectedValueOnce({
      response: {
        status: 409,
        data: { detail: { code: 'ACCOUNT_BALANCE_CONFLICT', message: '冲突3', current_cash_balance: 2222, current_reserve_cash: 333, current_broker_id: 2 } },
      },
    })
    vm.editAccount({ id: 'acc_b', name: '账户B', broker_id: 1, cash_balance: 1000, reserve_cash: 200, remarks: '' })
    vm.form.cash_balance = 9999
    vm.markFieldDirty('cash_balance')
    await vm.saveAccount()
    await flushPromises()
    expect(vm.editSnapshot.cash_balance).toBe(2222)
    expect(vm.editSnapshot.reserve_cash).toBe(333)
    expect(vm.form.reserve_cash).toBe(333)

    // 5) 用户把 cash_balance 从 1000 改成 1100 后又改回 1000，仅改备注；并发把服务端 cash_balance 改成了 1200 -> 不得发送 cash_balance 或写回 1000
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        return Promise.resolve({
          data: { status: 'success', data: [{ id: 'acc_r', name: '改回原值', broker_id: 1, cash_balance: 1200, reserve_cash: 200, remarks: 'concurrent' }] },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    mockApi.put
      .mockRejectedValueOnce({
        response: {
          status: 409,
          data: { detail: { code: 'ACCOUNT_BALANCE_CONFLICT', message: '备注冲突', current_name: '改回原值', current_broker_id: 1, current_remarks: 'concurrent', current_cash_balance: 1200, current_reserve_cash: 200 } },
        },
      })
      .mockResolvedValueOnce({ data: { status: 'success' } })

    vm.editAccount({ id: 'acc_r', name: '改回原值', broker_id: 1, cash_balance: 1000, reserve_cash: 200, remarks: 'orig' })
    await flushPromises()
    vm.form.cash_balance = 1100
    vm.markFieldDirty('cash_balance')
    vm.form.cash_balance = 1000
    vm.markFieldDirty('cash_balance')
    vm.form.remarks = 'user-remark'
    vm.markFieldDirty('remarks')
    await vm.saveAccount()
    await flushPromises()

    // 首次提交只包含 remarks，不得包含改回原值的 cash_balance
    const firstPayload = mockApi.put.mock.calls.at(-1)![1]
    expect(firstPayload.cash_balance).toBeUndefined()
    expect(firstPayload.remarks).toBe('user-remark')
    // 409 同步服务端 cash_balance=1200（而不是保留 1000 准备覆盖）
    expect(vm.form.cash_balance).toBe(1200)
    await vm.saveAccount()
    await flushPromises()
    const retryPayload = mockApi.put.mock.calls.at(-1)![1]
    expect(retryPayload.cash_balance).toBeUndefined()
    expect(retryPayload.remarks).toBe('user-remark')
  })

  it('NewBuyDialog invalidates previous broker rates immediately when switching to account B whose broker fetch fails', async () => {
    const store = useAccountStore()
    store.accounts = [
      { id: 'acc_a', name: 'A零佣', broker_id: 7 },
      { id: 'acc_b', name: 'B最低5元', broker_id: 8 },
    ] as any
    store.currentAccountId = 'acc_a'

    let failBrokers = false
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/brokers') {
        if (failBrokers) return Promise.reject(new Error('network'))
        return Promise.resolve({
          data: {
            status: 'success',
            data: [{ id: 7, name: '零费券商', commission_rate: 0, min_commission: 0, stamp_tax_rate: 0, transfer_fee_rate: 0 }],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })

    const wrapper = mount(NewBuyDialog, { props: { visible: true }, global: { stubs: elStubs } })
    await flushPromises()
    const vm = wrapper.vm as any
    vm.form.ts_code = '600519.SH'
    vm.form.price = 10
    vm.form.amount = 100
    expect(vm.feeEstimate.fee).toBe(0)

    // Switch to account B and fail /api/brokers -> MUST NOT retain account A's 0-rate!
    failBrokers = true
    store.switchAccount('acc_b')
    await flushPromises()
    expect(vm.brokerRatesFailed).toBe(true)
    expect(vm.feeEstimate.fee).toBe(5.02)
  })

  it('NewBuyDialog uses zero broker rates and cancels stale lookup on code edit', async () => {
    const store = useAccountStore()
    store.accounts = [{ id: 'acc_0', name: '零费率', broker_id: 7 }] as any
    store.currentAccountId = 'acc_0'

    const lookupDeferred = deferred<any>()
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/brokers') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [{ id: 7, name: '零费券商', commission_rate: 0, min_commission: 0, stamp_tax_rate: 0, transfer_fee_rate: 0 }],
          },
        })
      }
      if (url.startsWith('/api/stocks/info/')) {
        return lookupDeferred.promise
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })

    const wrapper = mount(NewBuyDialog, {
      props: { visible: true },
      global: { stubs: elStubs },
    })
    await flushPromises()

    const vm = wrapper.vm as any
    vm.form.ts_code = '600000.SH'
    const pLookup = vm.lookupStockName()
    expect(vm.lookingUp).toBe(true)

    // Change code while lookup for 600000.SH is in flight
    vm.form.ts_code = '000001.SZ'
    await flushPromises()
    expect(vm.lookingUp).toBe(false)

    // Late 600000.SH response arrives -> ignored!
    lookupDeferred.resolve({
      data: { status: 'success', data: { ts_code: '600000.SH', name: '浦发银行', price: 9.99 } },
    })
    await pLookup
    expect(vm.form.name).toBe('')
    expect(vm.form.price).toBe(0)

    // Zero broker rates applied to estimate preview
    vm.form.price = 10
    vm.form.amount = 100
    await flushPromises()
    expect(vm.feeEstimate.fee).toBe(0)
    expect(vm.feeEstimate.netTotal).toBe(1000)
  })

  it('StockWorkspaceDrawer cancels stale fallback context and closes trade dialog when account switches', async () => {
    const store = useAccountStore()
    store.accounts = [{ id: 'acc_a', name: 'A' }, { id: 'acc_b', name: 'B' }] as any
    store.currentAccountId = 'acc_a'

    const dAccA = deferred<any>()
    const dAccB = deferred<any>()
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/analysis/holdings/acc_a') return dAccA.promise
      if (url === '/api/analysis/holdings/acc_b') return dAccB.promise
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })

    const wrapper = mount(StockWorkspaceDrawer, {
      props: {
        visible: true,
        stock: { ts_code: '600519.SH', name: '贵州茅台' },
      },
      global: { stubs: elStubs },
    })
    await flushPromises()

    const vm = wrapper.vm as any
    vm.tradeDialogVisible = true
    vm.editingTransactionId = 99

    // Switch account while acc_a holdings request is still in flight
    store.switchAccount('acc_b')
    await flushPromises()
    expect(vm.tradeDialogVisible).toBe(false)
    expect(vm.editingTransactionId).toBeNull()

    dAccB.resolve({
      data: {
        status: 'success',
        cash_balance: 50000,
        reserve_cash: 0,
        total_assets: 50000,
        holdings: [{ ts_code: '600519.SH', name: '贵州茅台', quantity: 200, market_value: 200000 }],
      },
    })
    await flushPromises()
    expect(vm.effectiveHoldings.length).toBe(1)
    expect(vm.effectiveHoldings[0].quantity).toBe(200)

    // Late acc_a response must NOT overwrite acc_b's holdings
    dAccA.resolve({
      data: {
        status: 'success',
        cash_balance: 1000,
        reserve_cash: 0,
        total_assets: 1000,
        holdings: [{ ts_code: '600519.SH', name: '贵州茅台', quantity: 9999, market_value: 999999 }],
      },
    })
    await flushPromises()
    expect(vm.effectiveHoldings[0].quantity).toBe(200)
  })
})
