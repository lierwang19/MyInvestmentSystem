import { describe, it, expect, vi, beforeEach } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { flushPromises, mount } from '@vue/test-utils'
import { defineComponent, h } from 'vue'

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}))

const mockMessages = vi.hoisted(() => ({
  success: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
}))

vi.mock('../api', () => ({
  default: mockApi,
}))

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn() }),
  useRoute: () => ({ path: '/accounts-manage' }),
}))

vi.mock('element-plus', () => ({
  ElMessage: mockMessages,
  ElMessageBox: { confirm: vi.fn() },
}))

import { useAccountStore } from '../stores/account'
import AccountManagement from './AccountManagement.vue'

// Minimal table stub that renders real <tr> rows with column default slots and row click/dblclick events
const ElTableStub = defineComponent({
  name: 'ElTable',
  props: {
    data: { type: Array, default: () => [] },
    rowClassName: { type: Function, default: undefined },
  },
  emits: ['current-change', 'row-dblclick'],
  setup(props, { slots, emit }) {
    return () => {
      const colVNodes = slots.default ? slots.default() : []
      return h('table', { class: 'el-table' }, [
        h(
          'tbody',
          {},
          (props.data as any[]).map((row, rowIndex) => {
            const extraCls = props.rowClassName ? props.rowClassName({ row, rowIndex }) : ''
            return h(
              'tr',
              {
                class: ['el-table__row', extraCls].filter(Boolean).join(' '),
                key: row.id,
                onClick: () => emit('current-change', row),
                onDblclick: () => emit('row-dblclick', row),
              },
              colVNodes.map((col: any, ci: number) => {
                const cellSlot = col?.children?.default
                return h('td', { key: ci }, cellSlot ? cellSlot({ row, $index: rowIndex }) : null)
              }),
            )
          }),
        ),
      ])
    }
  },
})

const ElTableColumnStub = defineComponent({
  name: 'ElTableColumn',
  setup() {
    return () => null
  },
})

const ElSwitchStub = defineComponent({
  name: 'ElSwitch',
  props: {
    modelValue: { type: Boolean, default: false },
    loading: { type: Boolean, default: false },
    ariaLabel: { type: String, default: '' },
  },
  emits: ['update:modelValue', 'change'],
  setup(props, { emit }) {
    return () =>
      h('input', {
        type: 'checkbox',
        class: 'el-switch-stub',
        checked: props.modelValue,
        'aria-label': props.ariaLabel,
        onChange: (e: Event) => {
          const val = (e.target as HTMLInputElement).checked
          emit('update:modelValue', val)
          emit('change', val)
        },
      })
  },
})

const stubs = {
  'el-table': ElTableStub,
  'el-table-column': ElTableColumnStub,
  'el-switch': ElSwitchStub,
  'el-dialog': true,
  'el-form': true,
  'el-form-item': true,
  'el-input': true,
  'el-input-number': true,
  'el-select': true,
  'el-option': true,
  EmptyState: true,
}

describe('Account header visibility & custom drag-sort', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    localStorage.clear()
    vi.clearAllMocks()
  })

  it('useAccountStore filters headerAccounts, respects display_order, auto-switches when active is hidden, and allows 0 visible', async () => {
    const store = useAccountStore()
    store.switchAccount('acc-1')

    mockApi.get.mockResolvedValueOnce({
      data: {
        status: 'success',
        data: [
          { id: 'acc-1', name: 'A-01', show_in_header: true, display_order: 1 },
          { id: 'acc-2', name: 'B-02', show_in_header: true, display_order: 0 },
          { id: 'acc-3', name: 'C-03', show_in_header: false, display_order: 2 },
        ],
      },
    })

    await store.fetchAccounts()
    expect(store.accounts.map(a => a.id)).toEqual(['acc-2', 'acc-1', 'acc-3'])
    expect(store.headerAccounts.map(a => a.id)).toEqual(['acc-2', 'acc-1'])
    expect(store.currentAccountId).toBe('acc-1')

    // Hide currently active acc-1 -> auto-switch to first visible header account (acc-2)
    store.applyAccountsSnapshot([
      { id: 'acc-2', name: 'B-02', show_in_header: true, display_order: 0 },
      { id: 'acc-1', name: 'A-01', show_in_header: false, display_order: 1 },
      { id: 'acc-3', name: 'C-03', show_in_header: false, display_order: 2 },
    ])
    expect(store.headerAccounts.map(a => a.id)).toEqual(['acc-2'])
    expect(store.currentAccountId).toBe('acc-2')

    // Hide all accounts (0 visible) -> headerAccounts is empty, currentAccountId stays valid (acc-2)
    store.applyAccountsSnapshot([
      { id: 'acc-2', name: 'B-02', show_in_header: false, display_order: 0 },
      { id: 'acc-1', name: 'A-01', show_in_header: false, display_order: 1 },
      { id: 'acc-3', name: 'C-03', show_in_header: false, display_order: 2 },
    ])
    expect(store.headerAccounts).toEqual([])
    expect(store.currentAccountId).toBe('acc-2')
  })

  it('AccountManagement toggles show_in_header, auto-switches active account, and rolls back on error', async () => {
    const store = useAccountStore()
    store.switchAccount('acc-1')

    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [
              { id: 'acc-1', name: 'A-01', show_in_header: true, display_order: 0, total_assets: 100 },
              { id: 'acc-2', name: 'B-02', show_in_header: true, display_order: 1, total_assets: 200 },
            ],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    mockApi.put.mockResolvedValueOnce({ data: { status: 'success' } })

    const wrapper = mount(AccountManagement, {
      global: { directives: { loading: () => {} }, stubs },
    })
    await flushPromises()

    expect(wrapper.text()).toContain('顶栏显示 2 个')
    const switches = wrapper.findAll('input.el-switch-stub')
    expect(switches).toHaveLength(2)

    // Turn off acc-1 (currently active)
    await switches[0]!.setValue(false)
    await flushPromises()

    expect(mockApi.put).toHaveBeenCalledWith('/api/accounts-db/acc-1', { show_in_header: false })
    expect(store.headerAccounts.map(a => a.id)).toEqual(['acc-2'])
    expect(store.currentAccountId).toBe('acc-2')
    expect(wrapper.text()).toContain('顶栏显示 1 个')

    // Turn off acc-2 fails -> rolls back
    mockApi.put.mockRejectedValueOnce({ response: { data: { detail: 'network err' } } })
    await switches[1]!.setValue(false)
    await flushPromises()

    expect(mockMessages.error).toHaveBeenCalledWith('network err')
    expect(store.headerAccounts.map(a => a.id)).toEqual(['acc-2'])
    expect(wrapper.text()).toContain('顶栏显示 1 个')

    wrapper.unmount()
  })

  it('AccountManagement drag-and-drop reorders accounts and persists via PUT /api/accounts-db/order', async () => {
    const store = useAccountStore()

    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [
              { id: 'acc-1', name: 'A-01', show_in_header: true, display_order: 0, total_assets: 100 },
              { id: 'acc-2', name: 'B-02', show_in_header: true, display_order: 1, total_assets: 200 },
              { id: 'acc-3', name: 'C-03', show_in_header: true, display_order: 2, total_assets: 300 },
            ],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    mockApi.put.mockResolvedValueOnce({ data: { status: 'success', data: ['acc-3', 'acc-1', 'acc-2'] } })

    const wrapper = mount(AccountManagement, {
      global: { directives: { loading: () => {} }, stubs },
    })
    await flushPromises()

    expect(wrapper.findAll('.drag-handle')).toHaveLength(0)
    const rows = wrapper.findAll('tr.el-table__row')
    expect(rows).toHaveLength(3)
    expect((rows[0]!.element as HTMLTableRowElement).draggable).toBe(true)

    // Mock getBoundingClientRect so clientY=2 is in upper half (before)
    vi.spyOn(rows[0]!.element, 'getBoundingClientRect').mockReturnValue({
      top: 0,
      bottom: 40,
      height: 40,
      left: 0,
      right: 400,
      width: 400,
      x: 0,
      y: 0,
      toJSON: () => {},
    } as DOMRect)

    await rows[2]!.trigger('dragstart', {
      dataTransfer: { effectAllowed: '', setData: vi.fn() },
    })
    await rows[0]!.trigger('dragover', {
      clientY: 2,
      dataTransfer: { dropEffect: '' },
    })
    await rows[0]!.trigger('drop')
    await flushPromises()

    expect(mockApi.put).toHaveBeenCalledWith('/api/accounts-db/order', {
      account_ids: ['acc-3', 'acc-1', 'acc-2'],
    })
    expect(store.accounts.map(a => a.id)).toEqual(['acc-3', 'acc-1', 'acc-2'])
    expect(store.headerAccounts.map(a => a.id)).toEqual(['acc-3', 'acc-1', 'acc-2'])

    wrapper.unmount()
  })

  it('masks hidden row financial cells with ****, keeps name/remarks/broker visible, and excludes hidden rows from KPI totals', async () => {
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [
              {
                id: 'acc-1',
                name: '主力账户',
                remarks: '公开备注',
                broker_name: '平安证券',
                net_invested: 100000,
                holdings_value: 80000,
                cash_balance: 30000,
                reserve_cash: 0,
                total_assets: 110000,
                effective_total_assets: 110000,
                profit: 10000,
                profit_ratio: '10.00',
                show_in_header: true,
                display_order: 0,
              },
              {
                id: 'acc-2',
                name: '私密账户',
                remarks: '私密备注',
                broker_name: '华林证券',
                net_invested: 500000,
                holdings_value: 400000,
                cash_balance: 150000,
                reserve_cash: 50000,
                total_assets: 550000,
                effective_total_assets: 600000,
                profit: 50000,
                profit_ratio: '10.00',
                show_in_header: false,
                display_order: 1,
              },
            ],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })

    const wrapper = mount(AccountManagement, {
      global: { directives: { loading: () => {} }, stubs },
    })
    await flushPromises()

    const kpiText = wrapper.find('.dcs-grid-3').text()
    expect(kpiText).toContain('已显示 1 / 共 2 个账户')
    expect(kpiText).toContain('110,000.00')
    expect(kpiText).not.toContain('660,000.00')
    expect(kpiText).not.toContain('550,000.00')

    const rows = wrapper.findAll('tr.el-table__row')
    expect(rows).toHaveLength(2)

    // Visible row shows real numbers
    const row1Text = rows[0]!.text()
    expect(row1Text).toContain('主力账户')
    expect(row1Text).toContain('平安证券')
    expect(row1Text).toContain('110,000.00')
    expect(rows[0]!.findAll('.masked-val')).toHaveLength(0)

    // Hidden row keeps name/remarks/broker, masks all 6 financial columns with ****
    const row2Text = rows[1]!.text()
    expect(row2Text).toContain('私密账户')
    expect(row2Text).toContain('私密备注')
    expect(row2Text).toContain('华林证券')
    expect(row2Text).not.toContain('550,000.00')
    expect(row2Text).not.toContain('500,000.00')
    expect(row2Text).not.toContain('400,000.00')
    expect(row2Text).not.toContain('150,000.00')
    expect(row2Text).not.toContain('50,000.00')
    expect(rows[1]!.findAll('.masked-val')).toHaveLength(6)
    expect(rows[1]!.findAll('.pnl-pos, .pnl-neg, .ratio-badge')).toHaveLength(0)
    // No numeric tooltip/title leakage on masked row
    const row2Titles = rows[1]!.findAll('[title]').map(el => el.attributes('title') || '')
    expect(row2Titles.join(' ')).not.toMatch(/仓位|备用|计仓|550|500|400|150|50/)
    // KPI profit/loss counts exclude hidden row
    expect(kpiText).toContain('盈利 1 个')
    expect(kpiText).toContain('亏损 0 个')
    expect(kpiText).toContain('80,000.00')
    expect(kpiText).toContain('30,000.00')
    expect(kpiText).toContain('100,000.00')
    expect(kpiText).toContain('+¥10,000.00')

    // Dynamic transition: hide acc-1 too (0 visible) -> clears visible nodes and zeroes KPI
    mockApi.put.mockResolvedValueOnce({ data: { status: 'success' } })
    const acc1Switch = wrapper.find('input.el-switch-stub[aria-label="顶栏显示 主力账户"]')
    await acc1Switch.setValue(false)
    await flushPromises()

    const kpiZero = wrapper.find('.dcs-grid-3').text()
    expect(kpiZero).toContain('已显示 0 / 共 2 个账户')
    expect(kpiZero).toContain('盈利 0 个')
    expect(kpiZero).toContain('亏损 0 个')
    expect(kpiZero).not.toContain('110,000.00')
    expect(wrapper.findAll('tr.el-table__row')[0]!.findAll('.masked-val')).toHaveLength(6)
    expect(wrapper.findAll('tr.el-table__row')[0]!.findAll('.pnl-pos, .pnl-neg, .ratio-badge')).toHaveLength(0)

    wrapper.unmount()
  })

  it('prevents stale GET refresh from overwriting in-flight hide toggle and isolates switch events from row drag/select/edit', async () => {
    const store = useAccountStore()
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [
              { id: 'acc-1', name: 'A-01', show_in_header: true, display_order: 0, total_assets: 100000, profit: 5000, profit_ratio: '5.00' },
              { id: 'acc-2', name: 'B-02', show_in_header: true, display_order: 1, total_assets: 200000, profit: -1000, profit_ratio: '-0.50' },
            ],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })

    let resolveHide!: (v: any) => void
    const hidePending = new Promise((res) => { resolveHide = res })
    mockApi.put.mockImplementation((url: string) => {
      if (url === '/api/accounts-db/acc-1') return hidePending
      return Promise.resolve({ data: { status: 'success' } })
    })

    const wrapper = mount(AccountManagement, {
      global: { directives: { loading: () => {} }, stubs },
    })
    await flushPromises()

    const vm = wrapper.vm as any

    // 1. Clicking/dblclicking inside switch cell must NOT change selectedRow or open edit dialog
    const rows = wrapper.findAll('tr.el-table__row')
    const row2ToggleCell = rows[1]!.find('.header-toggle-cell')
    await row2ToggleCell.trigger('click')
    await row2ToggleCell.trigger('dblclick')
    expect(vm.selectedRow.id).toBe('acc-1')
    expect(vm.dialogVisible).toBe(false)

    // 2. Pressing mousedown on switch cell then dragging row must be blocked (no PUT /order)
    await row2ToggleCell.trigger('mousedown')
    await rows[1]!.trigger('dragstart', { dataTransfer: { effectAllowed: '', setData: vi.fn() } })
    await rows[0]!.trigger('dragover', { clientY: 2, dataTransfer: { dropEffect: '' } })
    await rows[0]!.trigger('drop')
    expect(mockApi.put).not.toHaveBeenCalledWith('/api/accounts-db/order', expect.anything())

    // 3. P1 race: toggle acc-1 OFF (PUT pending) -> refresh GET returns stale show_in_header:true -> PUT resolves
    const acc1Switch = wrapper.find('input.el-switch-stub[aria-label="顶栏显示 A-01"]')
    await acc1Switch.setValue(false)
    await vm.fetchAccounts()
    await flushPromises()

    // Even during stale GET, acc-1 remains masked and excluded from KPI
    expect(wrapper.findAll('tr.el-table__row')[0]!.findAll('.masked-val')).toHaveLength(6)
    expect(wrapper.find('.dcs-grid-3').text()).not.toContain('300,000.00')
    expect((wrapper.findAll('tr.el-table__row')[0]!.element as HTMLTableRowElement).draggable).toBe(true)

    resolveHide({ data: { status: 'success' } })
    await flushPromises()

    // After PUT resolves, acc-1 stays masked & hidden in store
    expect(wrapper.findAll('tr.el-table__row')[0]!.findAll('.masked-val')).toHaveLength(6)
    expect(store.headerAccounts.map(a => a.id)).toEqual(['acc-2'])

    // 4. Opposite P1 race: delayed stale GET starts while PUT is pending, PUT resolves FIRST, then stale GET returns
    let resolveDelayedGet!: (v: any) => void
    const delayedGet = new Promise((res) => { resolveDelayedGet = res })
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') return delayedGet
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })
    let resolveHide2!: (v: any) => void
    const hide2Pending = new Promise((res) => { resolveHide2 = res })
    mockApi.put.mockImplementation((url: string) => {
      if (url === '/api/accounts-db/acc-2') return hide2Pending
      return Promise.resolve({ data: { status: 'success' } })
    })

    const acc2Switch = wrapper.find('input.el-switch-stub[aria-label="顶栏显示 B-02"]')
    await acc2Switch.setValue(false)
    const fetchPromise = vm.fetchAccounts()

    // PUT resolves BEFORE delayed GET returns
    resolveHide2({ data: { status: 'success' } })
    await flushPromises()

    // Now delayed stale GET returns with show_in_header: true -> must be ignored!
    resolveDelayedGet({
      data: {
        status: 'success',
        data: [
          { id: 'acc-1', name: 'A-01', show_in_header: false, display_order: 0, total_assets: 100000 },
          { id: 'acc-2', name: 'B-02', show_in_header: true, display_order: 1, total_assets: 200000 },
        ],
      },
    })
    await fetchPromise
    await flushPromises()

    expect(wrapper.findAll('tr.el-table__row')[1]!.findAll('.masked-val')).toHaveLength(6)
    expect(store.headerAccounts).toEqual([])
    expect(vm.loading).toBe(false)

    wrapper.unmount()
  })

  it('keeps explicitly selected hidden account across normal fetchAccounts refreshes', async () => {
    const store = useAccountStore()
    mockApi.get.mockResolvedValue({
      data: {
        status: 'success',
        data: [
          { id: 'acc-1', name: 'A-01', show_in_header: true, display_order: 0 },
          { id: 'acc-2', name: 'B-02', show_in_header: false, display_order: 1 },
        ],
      },
    })

    await store.fetchAccounts()
    expect(store.currentAccountId).toBe('acc-1')

    // User explicitly navigates to hidden acc-2 (e.g. from Capital Flows button)
    store.switchAccount('acc-2')
    expect(store.currentAccountId).toBe('acc-2')

    // Subsequent background fetchAccounts() must NOT kick user back to acc-1
    await store.fetchAccounts()
    expect(store.currentAccountId).toBe('acc-2')

    // Hiding a different visible account while hidden acc-2 is active must NOT kick user off acc-2
    store.applyAccountsSnapshot(
      [
        { id: 'acc-1', name: 'A-01', show_in_header: false, display_order: 0 },
        { id: 'acc-2', name: 'B-02', show_in_header: false, display_order: 1 },
        { id: 'acc-3', name: 'C-03', show_in_header: true, display_order: 2 },
      ],
      { hiddenAccountId: 'acc-1' },
    )
    expect(store.currentAccountId).toBe('acc-2')
  })

  it('concurrent reorder failure preserves succeeded visibility toggle, and toggle failure rolls back on reordered row', async () => {
    const store = useAccountStore()
    store.switchAccount('acc-1')

    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [
              { id: 'acc-1', name: 'A-01', show_in_header: true, display_order: 0, total_assets: 100 },
              { id: 'acc-2', name: 'B-02', show_in_header: true, display_order: 1, total_assets: 200 },
            ],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [] } })
    })

    let rejectOrder!: (err: any) => void
    const orderPending = new Promise((_res, rej) => { rejectOrder = rej })
    mockApi.put.mockImplementation((url: string) => {
      if (url === '/api/accounts-db/order') return orderPending
      return Promise.resolve({ data: { status: 'success' } })
    })

    const wrapper = mount(AccountManagement, {
      global: { directives: { loading: () => {} }, stubs },
    })
    await flushPromises()

    const rows = wrapper.findAll('tr.el-table__row')
    vi.spyOn(rows[0]!.element, 'getBoundingClientRect').mockReturnValue({
      top: 0, bottom: 40, height: 40, left: 0, right: 400, width: 400, x: 0, y: 0, toJSON: () => {},
    } as DOMRect)

    // 1. Start reorder (stays pending)
    await rows[1]!.trigger('dragstart', { dataTransfer: { effectAllowed: '', setData: vi.fn() } })
    await rows[0]!.trigger('dragover', { clientY: 2, dataTransfer: { dropEffect: '' } })
    await rows[0]!.trigger('drop')

    // 2. While reorder is pending, hide acc-1 (succeeds immediately)
    const acc1Switch = wrapper.find('input.el-switch-stub[aria-label="顶栏显示 A-01"]')
    await acc1Switch.setValue(false)
    await flushPromises()

    // 3. Reorder fails -> order rolls back to [acc-1, acc-2], but acc-1 stays hidden!
    rejectOrder({ response: { data: { detail: 'order failed' } } })
    await flushPromises()

    expect(store.accounts.map(a => a.id)).toEqual(['acc-1', 'acc-2'])
    expect(store.headerAccounts.map(a => a.id)).toEqual(['acc-2'])

    // 4. Reverse race: toggle acc-2 starts pending -> reorder succeeds -> toggle fails -> live acc-2 rolls back to visible
    let rejectToggle!: (err: any) => void
    const togglePending = new Promise((_res, rej) => { rejectToggle = rej })
    mockApi.put.mockImplementation((url: string) => {
      if (url === '/api/accounts-db/acc-2') return togglePending
      return Promise.resolve({ data: { status: 'success' } })
    })

    const acc2Switch = wrapper.find('input.el-switch-stub[aria-label="顶栏显示 B-02"]')
    await acc2Switch.setValue(false)

    const rows2 = wrapper.findAll('tr.el-table__row')
    vi.spyOn(rows2[0]!.element, 'getBoundingClientRect').mockReturnValue({
      top: 0, bottom: 40, height: 40, left: 0, right: 400, width: 400, x: 0, y: 0, toJSON: () => {},
    } as DOMRect)
    await rows2[1]!.trigger('dragstart', { dataTransfer: { effectAllowed: '', setData: vi.fn() } })
    await rows2[0]!.trigger('dragover', { clientY: 2, dataTransfer: { dropEffect: '' } })
    await rows2[0]!.trigger('drop')
    await flushPromises()

    rejectToggle({ response: { data: { detail: 'toggle failed' } } })
    await flushPromises()

    expect(store.accounts.map(a => a.id)).toEqual(['acc-2', 'acc-1'])
    expect(store.headerAccounts.map(a => a.id)).toEqual(['acc-2'])

    wrapper.unmount()
  })

  it('409 conflict syncs unedited show_in_header from server so retry does not overwrite it', async () => {
    let getCount = 0
    mockApi.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        getCount += 1
        return Promise.resolve({
          data: {
            status: 'success',
            data: [
              {
                id: 'acc-1',
                name: 'A-01',
                broker_id: 1,
                remarks: getCount === 1 ? 'old' : 'server-remarks',
                cash_balance: 100,
                reserve_cash: 0,
                show_in_header: getCount === 1,
                total_assets: 100,
              },
            ],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [{ id: 1, name: '平安证券' }] } })
    })

    mockApi.put
      .mockRejectedValueOnce({
        response: {
          status: 409,
          data: {
            detail: {
              message: '账户备注已被其他操作更新',
              current_name: 'A-01',
              current_broker_id: 1,
              current_remarks: 'server-remarks',
              current_cash_balance: 100,
              current_reserve_cash: 0,
              current_show_in_header: false,
            },
          },
        },
      })
      .mockResolvedValueOnce({ data: { status: 'success' } })

    const wrapper = mount(AccountManagement, {
      global: { directives: { loading: () => {} }, stubs },
    })
    await flushPromises()

    const vm = wrapper.vm as any
    vm.editAccount(vm.accounts[0])
    vm.form.remarks = 'my-remarks'
    await vm.saveAccount()
    await flushPromises()

    // Unedited show_in_header must have synced to server's false
    expect(vm.form.show_in_header).toBe(false)

    // Retry save must NOT send show_in_header
    await vm.saveAccount()
    await flushPromises()

    const retryPayload = mockApi.put.mock.calls[1]![1]
    expect(retryPayload).not.toHaveProperty('show_in_header')
    expect(retryPayload).toMatchObject({
      remarks: 'my-remarks',
      expected_remarks: 'server-remarks',
    })

    wrapper.unmount()
  })
})
