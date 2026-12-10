import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, h, KeepAlive, nextTick, ref } from 'vue'

const mockState = vi.hoisted(() => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
  apiPatch: vi.fn(),
  apiDelete: vi.fn(),
  msgSuccess: vi.fn(),
  msgWarning: vi.fn(),
  msgError: vi.fn(),
  msgInfo: vi.fn(),
  msgBoxConfirm: vi.fn(),
}))

vi.mock('../api', () => ({
  default: {
    get: mockState.apiGet,
    post: mockState.apiPost,
    put: mockState.apiPut,
    patch: mockState.apiPatch,
    delete: mockState.apiDelete,
  },
  userMessage: (err: any, fallback: string) => err?.response?.data?.detail || fallback,
}))

vi.mock('element-plus', () => {
  const ElMessage = Object.assign(vi.fn(), {
    success: mockState.msgSuccess,
    warning: mockState.msgWarning,
    error: mockState.msgError,
    info: mockState.msgInfo,
  })
  return {
    ElMessage,
    ElMessageBox: { confirm: mockState.msgBoxConfirm },
  }
})

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn() }),
  useRoute: () => ({ query: {}, params: {} }),
}))

import { useAccountStore } from '../stores/account'
import { holdingsService, notifyHoldingsChanged, notifyStrategyChanged, notifyWatchlistChanged } from '../services/holdings'
import Watchlist from './Watchlist.vue'
import StockPool from './StockPool.vue'
import StrategySignals from './StrategySignals.vue'

function deferred<T = any>() {
  let resolve!: (v: T) => void
  let reject!: (e: any) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const ElTableStub = defineComponent({
  name: 'ElTableStub',
  props: ['data'],
  emits: ['sort-change', 'row-click', 'header-dragend'],
  provide() {
    return { tableData: () => (this as any).data }
  },
  template: '<div class="el-table-stub"><slot /></div>',
})

const commonStubs = {
  'el-autocomplete': true,
  'el-icon': true,
  'el-empty': true,
  'el-skeleton': true,
  'el-tooltip': { template: '<div><slot /></div>' },
  'el-tag': { template: '<span class="el-tag"><slot /></span>' },
  'el-select': {
    props: ['modelValue'],
    emits: ['update:modelValue', 'change'],
    template: '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value === \'\' ? null : (Number.isFinite(Number($event.target.value)) ? Number($event.target.value) : $event.target.value)); $emit(\'change\')"><slot /></select>',
  },
  'el-option': { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' },
  'el-button': {
    props: ['disabled', 'loading'],
    emits: ['click'],
    template: '<button :disabled="disabled || loading" @click="$emit(\'click\', $event)"><slot /></button>',
  },
  'el-dialog': {
    props: ['modelValue'],
    template: '<section v-if="modelValue"><slot /><slot name="footer" /></section>',
  },
  'el-drawer': {
    props: ['modelValue'],
    template: '<section v-if="modelValue"><slot /></section>',
  },
  'el-alert': {
    props: ['title', 'type', 'description'],
    template: '<div class="el-alert-stub" :data-type="type">{{ title }}<slot /></div>',
  },
  'el-input': defineComponent({
    props: ['modelValue', 'disabled'],
    emits: ['update:modelValue', 'blur', 'keyup'],
    setup(props, { emit }) {
      return () =>
        h('input', {
          class: 'el-input-stub',
          value: props.modelValue,
          disabled: props.disabled,
          onInput: (e: any) => emit('update:modelValue', e.target.value),
          onBlur: (e: any) => emit('blur', e),
          onKeyup: (e: any) => emit('keyup', e),
        })
    },
  }),
  'el-progress': true,
  'el-table': ElTableStub,
  'el-table-column': {
    props: ['label', 'prop'],
    inject: ['tableData'],
    template: '<div class="el-col-stub" :data-label="label"><div v-for="(row, i) in (tableData() || [])" :key="i"><slot :row="row" /></div></div>',
  },
  'AiDiagnosisPanel': true,
  'StockWorkspaceDrawer': defineComponent({
    name: 'StockWorkspaceDrawerStub',
    emits: ['trade-success', 'select-stock', 'update:visible'],
    template: '<div class="stock-workspace-stub" />',
  }),
  'StockRiskScoreDrawer': true,
  'EmptyState': true,
}

describe('Wave 5 Batch 5B frontend invariants', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    sessionStorage.clear()
    holdingsService.invalidateHoldingsCache()
    setActivePinia(createPinia())
  })

  it('Watchlist blocks stale GET resurrection after delete, dedups Enter+blur remark save without clobbering row B, and refreshes via watchlistRevision on keep-alive activation', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [{ id: 'acc-1', name: '账户1' } as any]
    accountStore.currentAccountId = 'acc-1'

    const staleGet = deferred<any>()
    const saveRowA = deferred<any>()
    let getCount = 0

    mockState.apiGet.mockImplementation((url: string) => {
      if (url === '/api/watchlist') {
        getCount++
        if (getCount === 1) {
          return Promise.resolve({
            data: {
              accounts: [],
              removed_count: 0,
              data: [
                { id: 1, ts_code: '600519.SH', name: '贵州茅台', latest: 1100, added_price: 1000, note: '旧A', industry_l1: '食品饮料' },
                { id: 2, ts_code: '000001.SZ', name: '平安银行', latest: 12, added_price: 10, note: '旧B', industry_l1: '银行' },
              ],
            },
          })
        }
        if (getCount === 2) return staleGet.promise
        return Promise.resolve({
          data: {
            accounts: [],
            removed_count: 1,
            data: [
              { id: 2, ts_code: '000001.SZ', name: '平安银行', latest: 12, added_price: 10, note: '新B同步', industry_l1: '银行' },
              { id: 3, ts_code: '601318.SH', name: '中国平安', latest: 50, added_price: 45, note: '', industry_l1: '非银金融' },
            ],
          },
        })
      }
      if (url === '/api/analysis/holdings/acc-1') {
        return Promise.resolve({
          data: {
            status: 'success',
            holdings: [{ ts_code: '600519.SH', name: '贵州茅台', quantity: 100, market_value: 110000 }],
          },
        })
      }
      if (url === '/api/strategy/dashu_v1/config') {
        return Promise.resolve({ data: { data: { config: { buy_rules: { position_limits: { max_industry_pct: 5 } } } } } })
      }
      return Promise.resolve({ data: {} })
    })
    mockState.apiPut.mockReturnValue(saveRowA.promise)
    mockState.apiDelete.mockResolvedValue({ data: { status: 'success' } })
    mockState.apiPost.mockResolvedValue({ data: { engine: 'rule_summary_fallback', content: '# 报告' } })
    mockState.msgBoxConfirm.mockResolvedValue('confirm')

    const active = ref(true)
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, null, active.value ? [h(Watchlist)] : [])
      },
    })
    const wrapper = mount(Host, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()

    // 1. Trigger AI diagnosis and verify computed change_from_added_pct (+10%) & is_held are sent
    const aiBtn = wrapper.findAll('button').find((b) => b.text().includes('AI 深度诊断'))!
    await aiBtn.trigger('click')
    await flushPromises()
    const diagCall = mockState.apiPost.mock.calls.find(([u]) => u === '/api/strategy/ai-diagnose/watchlist')!
    expect(diagCall[1].items[0].ts_code).toBe('600519.SH')
    expect(diagCall[1].items[0].change_from_added_pct).toBeCloseTo(10, 5)
    expect(diagCall[1].items[0].is_held).toBe(true)

    // 2. Edit remark on row 1, trigger Enter AND blur synchronously -> only 1 PUT request
    const noteCol = wrapper.find('[data-label="备注"]')
    await noteCol.findAll('.note-text')[0]!.trigger('click')
    await nextTick()
    const inputA = wrapper.find('.el-input-stub')
    await inputA.setValue('新备注A')
    await inputA.trigger('keyup.enter')
    await inputA.trigger('blur')
    expect(mockState.apiPut).toHaveBeenCalledTimes(1)
    expect(mockState.apiPut).toHaveBeenCalledWith('/api/watchlist/1', { note: '新备注A' })

    // Switch to editing row 2 BEFORE row 1's PUT resolves -> row 1 resolving must NOT clobber row 2's editor!
    await wrapper.find('[data-label="备注"]').findAll('.note-text')[0]!.trigger('click')
    await nextTick()
    const inputB = wrapper.find('.el-input-stub')
    await inputB.setValue('草稿B')
    saveRowA.resolve({ data: { status: 'success' } })
    await flushPromises()
    expect((wrapper.find('.el-input-stub').element as HTMLInputElement).value).toBe('草稿B')
    // Close row 2 editor via Esc so stale edit stays clean
    await wrapper.find('.el-input-stub').trigger('keyup.esc')

    // 3. Stale GET started before delete must NOT resurrect deleted row 1
    const refreshBtn = wrapper.findAll('button').find((b) => b.text().trim() === '刷新')!
    await refreshBtn.trigger('click') // starts getCount === 2 (pending staleGet)
    const removeBtns = wrapper.find('[data-label="操作"]').findAll('button')
    await removeBtns[0]!.trigger('click') // deletes row 1
    await flushPromises()
    expect(wrapper.find('[data-label="股票"]').text()).not.toContain('600519.SH')

    staleGet.resolve({
      data: {
        accounts: [],
        removed_count: 0,
        data: [{ id: 1, ts_code: '600519.SH', name: '贵州茅台', latest: 1100 }],
      },
    })
    await flushPromises()
    expect(wrapper.find('[data-label="股票"]').text()).not.toContain('600519.SH')

    // Deactivate, simulate activation GET failure -> preserves retry; reactivate -> retries and succeeds;
    // Also reject mid-flight stale GET if watchlistRevision bumps while GET is pending
    let failOnce = true
    const midFlightGet = deferred<any>()
    const originalImpl = mockState.apiGet.getMockImplementation()!
    mockState.apiGet.mockImplementation((url: string, config?: any) => {
      if (url === '/api/watchlist') {
        getCount++
        if (failOnce) {
          failOnce = false
          return Promise.reject(new Error('network down'))
        }
        return midFlightGet.promise
      }
      return originalImpl(url, config)
    })

    active.value = false
    await flushPromises()
    notifyWatchlistChanged()
    active.value = true
    await flushPromises() // activation GET fails -> lastWatchlistRev must NOT be consumed!

    active.value = false
    await flushPromises()
    active.value = true
    await nextTick() // retries GET (midFlightGet is now in flight)

    // External revision bump arrives BEFORE midFlightGet resolves -> midFlightGet is stale and triggers fresh reload
    notifyWatchlistChanged()
    mockState.apiGet.mockImplementation((url: string, config?: any) => {
      if (url === '/api/watchlist') {
        getCount++
        return Promise.resolve({
          data: {
            accounts: [],
            removed_count: 1,
            data: [{ id: 9, ts_code: '600036.SH', name: '招商银行', latest: 35, added_price: 30, note: '' }],
          },
        })
      }
      return originalImpl(url, config)
    })
    midFlightGet.resolve({
      data: {
        accounts: [],
        removed_count: 0,
        data: [{ id: 2, ts_code: '000001.SZ', name: '平安银行', latest: 12 }],
      },
    })
    await flushPromises()
    expect(wrapper.find('[data-label="股票"]').text()).toContain('600036.SH')
    expect(wrapper.find('[data-label="股票"]').text()).not.toContain('000001.SZ')
    wrapper.unmount()
  })

  it('StockPool formats 0.00% neutrally, recovers risk scan status on keep-alive activation, and uses controlled sort + controller_pledge_pct + integer l1_holding_count for AI', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [{ id: 'acc-1', name: '账户1' } as any]
    accountStore.currentAccountId = 'acc-1'

    let riskStatusCalls = 0
    mockState.apiGet.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        return Promise.resolve({ data: { status: 'success', data: [{ id: 'acc-1', name: '账户1' }] } })
      }
      if (url === '/api/analysis/stock-pool') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [
              {
                ts_code: '600001.SH',
                name: '平盘高分',
                tdx_l1: '银行',
                industry: '银行',
                score: 92,
                latest: 10.0,
                pct_chg: 0,
                rise_from_1y_low_pct: 0,
                low_252d: 10.0,
                pb: 0.9,
                pe: 7.0,
                roe_ttm: 12.8,
                controller_pledge_pct: 25.5,
                risk_level: 'low',
              },
              {
                ts_code: '600002.SH',
                name: '低PB次分',
                tdx_l1: '医药生物',
                industry: '化学制药',
                score: 80,
                latest: 20.0,
                pct_chg: 1.5,
                rise_from_1y_low_pct: 5.0,
                low_252d: 19.0,
                pb: 0.45,
                pe: 6.0,
                roe_ttm: 11.0,
                controller_pledge_pct: 8.2,
                risk_level: 'low',
              },
            ],
          },
        })
      }
      if (url === '/api/analysis/risk-flags/scan-status') {
        riskStatusCalls++
        if (riskStatusCalls === 1) return Promise.resolve({ data: { status: 'running', progress: 50, total: 100 } })
        return Promise.resolve({ data: { status: 'done', progress: 100, total: 100, message: '扫描完成' } })
      }
      if (url === '/api/analysis/holdings/acc-1') {
        return Promise.resolve({
          data: {
            status: 'success',
            industry_l1_stats: [{ industry: '银行', actual_weight: 0.045 }],
            holdings: [
              { ts_code: '600036.SH', industry_l1: '银行', quantity: 100, market_value: 4500 },
              { ts_code: '601398.SH', industry_l1: '银行', quantity: 200, market_value: 2000 },
            ],
          },
        })
      }
      if (url === '/api/watchlist/codes') return Promise.resolve({ data: { status: 'success', codes: [] } })
      if (url === '/api/market/current') return Promise.resolve({ data: { status: 'success', data: { pb: 1.6, target_position_pct: '80%' } } })
      return Promise.resolve({ data: {} })
    })
    mockState.apiPost.mockResolvedValue({ data: { engine: 'rule_summary_fallback', content: '# 选股池' } })

    const active = ref(true)
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, null, active.value ? [h(StockPool)] : [])
      },
    })
    const wrapper = mount(Host, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()

    // 1. Verify flat 0.00% / 0.0% neutral display (no ▲ / ▼)
    const priceText = wrapper.find('[data-label="现价/涨跌"]').text()
    expect(priceText).toContain('0.00%')
    expect(priceText).not.toContain('▲0.00%')
    const low1yCol = wrapper.find('[data-label="距1年低"]')
    expect(low1yCol.find('.chg-neu').text()).toBe('0.0%')

    // 2. While risk scan is running, deactivate and reactivate after backend completes -> button re-enables!
    const riskBtnRunning = wrapper.findAll('button').find((b) => b.text().includes('风险扫描中'))!
    expect(riskBtnRunning.attributes('disabled')).toBeDefined()
    active.value = false
    await flushPromises()
    active.value = true
    await flushPromises()
    const riskBtnReady = wrapper.findAll('button').find((b) => b.text().includes('全市场风险扫描'))!
    expect(riskBtnReady.attributes('disabled')).toBeUndefined()

    // 3. Sort table by PB ascending -> AI payload takes sorted order (0.45 first), real controller_pledge_pct & integer l1_holding_count=2
    const tableStub = wrapper.findComponent(ElTableStub)
    tableStub.vm.$emit('sort-change', { prop: 'pb', order: 'ascending' })
    await flushPromises()

    const aiBtn = wrapper.findAll('button').find((b) => b.text().includes('AI 深度诊断'))!
    await aiBtn.trigger('click')
    await flushPromises()
    const diagCall = mockState.apiPost.mock.calls.find(([u]) => u === '/api/strategy/ai-diagnose/stock-pool')!
    expect(diagCall[1].sort_summary).toBe('pb (ascending)')
    expect(diagCall[1].items[0].ts_code).toBe('600002.SH')
    expect(diagCall[1].items[0].pledge_ratio_pct).toBe(8.2)
    expect(diagCall[1].items[0].l1_holding_count).toBe(0)
    expect(diagCall[1].items[1].ts_code).toBe('600001.SH')
    expect(diagCall[1].items[1].pledge_ratio_pct).toBe(25.5)
    expect(diagCall[1].items[1].l1_holding_count).toBe(2)

    // 4. Drawer trade-success reloads holdings + watchlistRevision change waits for fresh codes before AI
    const prevWlCodeCalls = mockState.apiGet.mock.calls.filter(([u]) => u === '/api/watchlist/codes').length
    const prevPostCalls = mockState.apiPost.mock.calls.filter(([u]) => u === '/api/strategy/ai-diagnose/stock-pool').length
    const baseImpl = mockState.apiGet.getMockImplementation()!
    mockState.apiGet.mockImplementation((url: string, config?: any) => {
      if (url === '/api/analysis/holdings/acc-1') {
        return Promise.resolve({
          data: {
            status: 'success',
            industry_l1_stats: [{ industry: '医药生物', actual_weight: 0.03 }],
            holdings: [
              { ts_code: '600002.SH', industry_l1: '医药生物', quantity: 500, market_value: 10000 },
            ],
          },
        })
      }
      if (url === '/api/watchlist/codes') {
        return Promise.resolve({ data: { status: 'success', codes: ['600002.SH'] } })
      }
      return baseImpl(url, config)
    })

    const workspaceDrawer = wrapper.findComponent({ name: 'StockWorkspaceDrawerStub' })
    workspaceDrawer.vm.$emit('trade-success')
    await flushPromises()
    notifyWatchlistChanged()
    await aiBtn.trigger('click')
    await flushPromises()

    expect(mockState.apiGet.mock.calls.filter(([u]) => u === '/api/watchlist/codes').length).toBeGreaterThan(prevWlCodeCalls)
    const postCallsAfterTrade = mockState.apiPost.mock.calls.filter(([u]) => u === '/api/strategy/ai-diagnose/stock-pool')
    expect(postCallsAfterTrade.length).toBe(prevPostCalls + 1)
    const latestPayload = postCallsAfterTrade[postCallsAfterTrade.length - 1]![1]
    const medStock = latestPayload.items.find((x: any) => x.ts_code === '600002.SH')
    const bankStock = latestPayload.items.find((x: any) => x.ts_code === '600001.SH')
    expect(medStock.is_held).toBe(true)
    expect(medStock.in_watchlist).toBe(true)
    expect(medStock.l1_holding_count).toBe(1)
    expect(bankStock.l1_holding_count).toBe(0)

    // External watchlist revision bump with failed /api/watchlist/codes blocks stale StockPool AI diagnosis
    const postCountBeforeFail = mockState.apiPost.mock.calls.filter(([u]) => u === '/api/strategy/ai-diagnose/stock-pool').length
    notifyWatchlistChanged()
    mockState.apiGet.mockImplementation((url: string, config?: any) => {
      if (url === '/api/watchlist/codes') return Promise.reject(new Error('codes failed'))
      return baseImpl(url, config)
    })
    await aiBtn.trigger('click')
    await flushPromises()
    expect(mockState.apiPost.mock.calls.filter(([u]) => u === '/api/strategy/ai-diagnose/stock-pool').length).toBe(postCountBeforeFail)
    expect(mockState.msgWarning).toHaveBeenCalled()

    wrapper.unmount()
  })

  it('StrategySignals refreshes via keep-alive revisions and clears mismatched snapshot + blocks AI when param change inspect fails', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [{ id: 'acc-1', name: '账户1' } as any]
    accountStore.currentAccountId = 'acc-1'

    let inspectCalls = 0
    const nextInspect = deferred<any>()

    mockState.apiGet.mockImplementation((url: string, config?: any) => {
      if (url === '/api/strategy/inspect/acc-1') {
        inspectCalls++
        if (inspectCalls === 1) {
          return Promise.resolve({
            data: {
              status: 'success',
              inspected_at: '2026-12-02 10:00:00',
              snapshot_hash: 'snap_hash_v1',
              params: { max_industry_pct: 5, max_total_pos_pct: 90, min_roe_buy: 10, min_roe_add: 8 },
              overview: { market_pb: 1.5, cash_balance: 10000, deployable_cash: 10000 },
              sell_candidates: [{ ts_code: '600519.SH', name: '贵州茅台', rise_from_1y_low_pct: 120, price: 1500, suggested_shares: 100, estimated_amount: 150000 }],
              overweight_industries: [],
              add_candidates: [],
              frozen_holdings: [],
              new_buy_candidates: [],
              pending_verification: [],
            },
          })
        }
        if (inspectCalls === 2 && Number(config?.params?.min_roe_buy) === 12) {
          return Promise.reject({ response: { data: { detail: '网络超时' } } })
        }
        if (inspectCalls === 3) {
          return nextInspect.promise
        }
        return Promise.resolve({
          data: {
            status: 'success',
            inspected_at: '2026-12-02 10:05:00',
            snapshot_hash: 'snap_hash_v4',
            params: { max_industry_pct: 3, max_total_pos_pct: 90, min_roe_buy: 10, min_roe_add: 8 },
            overview: { market_pb: 1.5, cash_balance: 8000, deployable_cash: 8000 },
            sell_candidates: [],
            overweight_industries: [],
            add_candidates: [],
            frozen_holdings: [],
            new_buy_candidates: [],
            pending_verification: [],
          },
        })
      }
      if (url === '/api/analysis/holdings/acc-1') {
        return Promise.resolve({ data: { status: 'success', holdings: [] } })
      }
      return Promise.resolve({ data: {} })
    })

    const active = ref(true)
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, null, active.value ? [h(StrategySignals)] : [])
      },
    })
    const wrapper = mount(Host, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()
    expect(inspectCalls).toBe(1)
    expect(wrapper.text()).toContain('贵州茅台')

    // Change min_roe_buy select (index 2) to 12 which rejects -> clears stale snapshot & blocks AI
    const selects = wrapper.findAll('select')
    await selects[2]!.setValue('12')
    await flushPromises()

    expect(wrapper.text()).not.toContain('贵州茅台')
    expect(wrapper.find('[data-type="error"]').text()).toContain('网络超时')
    const aiBtnAfterErr = wrapper.findAll('button').find((b) => b.text().includes('AI 深度诊断'))!
    expect(aiBtnAfterErr.attributes('disabled')).toBeDefined()

    // Deactivate, notify holdings + strategy changes, reactivate -> reloads automatically
    active.value = false
    await flushPromises()
    notifyHoldingsChanged('acc-1')
    notifyStrategyChanged()
    active.value = true
    await nextTick()
    expect(inspectCalls).toBe(3)
    nextInspect.resolve({
      data: {
        status: 'success',
        inspected_at: '2026-12-02 10:06:00',
        snapshot_hash: 'snap_hash_v3',
        params: { max_industry_pct: 5, max_total_pos_pct: 90, min_roe_buy: 12, min_roe_add: 8 },
        overview: { market_pb: 1.5, cash_balance: 9000, deployable_cash: 9000 },
        sell_candidates: [],
        overweight_industries: [],
        add_candidates: [],
        frozen_holdings: [],
        new_buy_candidates: [],
        pending_verification: [],
      },
    })
    await flushPromises()
    expect(wrapper.find('[data-type="error"]').exists()).toBe(false)
    const aiBtnRecovered = wrapper.findAll('button').find((b) => b.text().includes('AI 深度诊断'))!
    expect(aiBtnRecovered.attributes('disabled')).toBeUndefined()

    // Consecutive second trade on the SAME account must stay reactive cleanly
    active.value = false
    await flushPromises()
    notifyHoldingsChanged('acc-1')
    active.value = true
    await flushPromises()
    expect(inspectCalls).toBe(4)
    expect(wrapper.findAll('button').find((b) => b.text().includes('AI 深度诊断'))!.attributes('disabled')).toBeUndefined()

    // Triggering AI sends expected_snapshot_hash; 409 conflict refreshes inspection automatically
    mockState.apiPost.mockRejectedValueOnce({
      response: { status: 409, data: { detail: '快照已过期' } },
    })
    await wrapper.findAll('button').find((b) => b.text().includes('AI 深度诊断'))!.trigger('click')
    await flushPromises()
    const ssPost = mockState.apiPost.mock.calls.find(([u]) => u === '/api/strategy/inspect/acc-1/ai-diagnose')!
    expect(ssPost[2]?.params?.expected_snapshot_hash).toBe('snap_hash_v4')
    expect(inspectCalls).toBe(5)

    wrapper.unmount()
  })

  it('StrategySignals ignores a late 409 from an older diagnosis when a newer inspection snapshot is already displayed', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [{ id: 'acc-1', name: '账户1' } as any]
    accountStore.currentAccountId = 'acc-1'

    const mkInspect = (hash: string, name: string, roe: number) => ({
      data: {
        status: 'success',
        inspected_at: '2026-12-02 11:00:00',
        snapshot_hash: hash,
        params: { max_industry_pct: 5, max_total_pos_pct: 90, min_roe_buy: roe, min_roe_add: 8 },
        overview: { market_pb: 1.5, cash_balance: 1000, deployable_cash: 1000 },
        sell_candidates: [{ ts_code: '600519.SH', name, rise_from_1y_low_pct: 120, price: 1500, suggested_shares: 100, estimated_amount: 150000 }],
        overweight_industries: [],
        add_candidates: [],
        frozen_holdings: [],
        new_buy_candidates: [],
        pending_verification: [],
      },
    })
    let inspectCalls = 0
    mockState.apiGet.mockImplementation((url: string, config?: any) => {
      if (url === '/api/strategy/inspect/acc-1') {
        inspectCalls++
        return Promise.resolve(Number(config?.params?.min_roe_buy) === 12 ? mkInspect('hash_B', '快照B股票', 12) : mkInspect('hash_A', '快照A股票', 10))
      }
      if (url === '/api/analysis/holdings/acc-1') return Promise.resolve({ data: { status: 'success', holdings: [] } })
      return Promise.resolve({ data: {} })
    })
    const staleDiag = deferred<any>()
    mockState.apiPost.mockReturnValue(staleDiag.promise)

    const wrapper = mount(StrategySignals, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()
    expect(inspectCalls).toBe(1)

    await wrapper.findAll('button').find((b) => b.text().includes('AI 深度诊断'))!.trigger('click')
    await flushPromises()

    // Newer inspection B is applied while diagnosis A is still pending
    await wrapper.findAll('select')[2]!.setValue('12')
    await flushPromises()
    expect(inspectCalls).toBe(2)
    expect(wrapper.text()).toContain('快照B股票')

    staleDiag.reject({ response: { status: 409, data: { detail: '快照已过期' } } })
    await flushPromises()

    // Late 409 for snapshot A must neither clear B nor trigger another inspection
    expect(inspectCalls).toBe(2)
    expect(wrapper.text()).toContain('快照B股票')
    wrapper.unmount()
  })

  it('StockPool shares a single in-flight risk status request across mount/activation and re-syncs afterwards', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [{ id: 'acc-1', name: '账户1' } as any]
    accountStore.currentAccountId = 'acc-1'

    const first = deferred<any>()
    let statusCalls = 0
    let poolFetches = 0
    mockState.apiGet.mockImplementation((url: string) => {
      if (url === '/api/analysis/risk-flags/scan-status') {
        statusCalls++
        if (statusCalls === 1) return first.promise
        return Promise.resolve({ data: { status: 'done', progress: 10, total: 10, message: '完成' } })
      }
      if (url === '/api/accounts-db') return Promise.resolve({ data: { status: 'success', data: [{ id: 'acc-1', name: '账户1' }] } })
      if (url === '/api/analysis/stock-pool') { poolFetches++; return Promise.resolve({ data: { status: 'success', data: [] } }) }
      if (url === '/api/analysis/holdings/acc-1') return Promise.resolve({ data: { status: 'success', holdings: [] } })
      if (url === '/api/watchlist/codes') return Promise.resolve({ data: { status: 'success', codes: [] } })
      return Promise.resolve({ data: {} })
    })

    const active = ref(true)
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, null, active.value ? [h(StockPool)] : [])
      },
    })
    const wrapper = mount(Host, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()
    expect(statusCalls).toBe(1) // mount sync still in flight

    active.value = false
    await flushPromises()
    active.value = true
    await flushPromises()
    // Activation must not fire a second concurrent request while the first is pending
    expect(statusCalls).toBe(1)

    first.resolve({ data: { status: 'running', progress: 1, total: 10 } })
    await flushPromises()
    // Queued re-sync runs after the stale request completes and applies the fresh terminal state
    expect(statusCalls).toBe(2)
    // stale running was observed, so the terminal done must refresh the pool
    expect(poolFetches).toBeGreaterThanOrEqual(2)
    const riskBtn = wrapper.findAll('button').find((b) => b.text().includes('全市场风险扫描'))
    expect(riskBtn?.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })
})
