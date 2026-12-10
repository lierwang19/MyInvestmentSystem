import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, shallowMount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { defineComponent, h, KeepAlive, nextTick, reactive, ref } from 'vue'

const mocks = vi.hoisted(() => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
  apiDelete: vi.fn(),
  ivGetSummary: vi.fn(),
  ivGetHistory: vi.fn(),
  ivRefresh: vi.fn(),
  ivApplyAnchor: vi.fn(),
  rpsScreen: vi.fn(),
  rpsRefresh: vi.fn(),
  pfGetDefaults: vi.fn(),
  pfGenerate: vi.fn(),
  settingsGetAll: vi.fn(),
  settingsGet: vi.fn(),
  routerPush: vi.fn(),
  routerReplace: vi.fn(),
  routeState: null as any,
  msgSuccess: vi.fn(),
  msgWarning: vi.fn(),
  msgError: vi.fn(),
  msgInfo: vi.fn(),
  msgBoxConfirm: vi.fn(),
}))

vi.mock('../api', () => ({
  default: {
    get: mocks.apiGet,
    post: mocks.apiPost,
    put: mocks.apiPut,
    delete: mocks.apiDelete,
  },
  userMessage: (err: any, fallback: string) => err?.response?.data?.detail || fallback,
}))

vi.mock('../services/industryValuation', () => ({
  industryValuationService: {
    getSummary: mocks.ivGetSummary,
    getHistory: mocks.ivGetHistory,
    refresh: mocks.ivRefresh,
    applyAnchor: mocks.ivApplyAnchor,
  },
}))

vi.mock('../services/rpsScreener', () => ({
  rpsScreenerService: {
    screen: mocks.rpsScreen,
    refresh: mocks.rpsRefresh,
  },
}))

vi.mock('../services/portfolio', () => ({
  portfolioService: {
    getDefaults: mocks.pfGetDefaults,
    generate: mocks.pfGenerate,
  },
}))

vi.mock('../services/settings', () => ({
  settingsService: {
    getAll: mocks.settingsGetAll,
    get: mocks.settingsGet,
  },
}))

vi.mock('echarts', () => {
  const inst = { setOption: vi.fn(), dispose: vi.fn(), resize: vi.fn(), clear: vi.fn() }
  return {
    default: { init: vi.fn(() => inst), graphic: { LinearGradient: vi.fn() } },
    init: vi.fn(() => inst),
    graphic: { LinearGradient: vi.fn() },
  }
})

vi.mock('../utils/echarts', () => {
  const inst = { setOption: vi.fn(), dispose: vi.fn(), resize: vi.fn(), clear: vi.fn() }
  return {
    default: { init: vi.fn(() => inst), graphic: { LinearGradient: vi.fn() } },
  }
})

vi.mock('element-plus', () => {
  const ElMessage = Object.assign(vi.fn(), {
    success: mocks.msgSuccess,
    warning: mocks.msgWarning,
    error: mocks.msgError,
    info: mocks.msgInfo,
  })
  return {
    ElMessage,
    ElMessageBox: { confirm: mocks.msgBoxConfirm },
  }
})

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: mocks.routerPush, replace: mocks.routerReplace }),
  useRoute: () => mocks.routeState,
}))

import { useAccountStore } from '../stores/account'
import { holdingsService, notifyHoldingsChanged, getAccountRevision } from '../services/holdings'
import IndustryValuation from './IndustryValuation.vue'
import HoldingsAnalysis from './HoldingsAnalysis.vue'
import CapitalFlows from './CapitalFlows.vue'
import RpsScreener from './RpsScreener.vue'
import Portfolio from './Portfolio.vue'
import OpsWorkspace from '../components/settings/OpsWorkspace.vue'
import SystemSettings from './SystemSettings.vue'

mocks.routeState = reactive({ path: '/holdings', query: {} as Record<string, any>, meta: {} as Record<string, any> })

function deferred<T = any>() {
  let resolve!: (v: T) => void
  let reject!: (e: any) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

const commonStubs = {
  'el-icon': true,
  'el-empty': true,
  'el-skeleton': true,
  'el-progress': true,
  'el-tooltip': { template: '<div><slot /></div>' },
  'el-tag': { template: '<span class="el-tag"><slot /></span>' },
  'el-alert': { props: ['title', 'type'], template: '<div class="el-alert-stub" :data-type="type">{{ title }}<slot /></div>' },
  'el-dialog': {
    props: ['modelValue', 'title'],
    template: '<section v-if="modelValue" class="el-dialog-stub" :data-title="title"><slot /><slot name="footer" /></section>',
  },
  'el-drawer': { props: ['modelValue'], template: '<section v-if="modelValue"><slot /></section>' },
  'el-select': {
    props: ['modelValue'],
    emits: ['update:modelValue', 'change'],
    template: '<select :value="modelValue" @change="$emit(\'update:modelValue\', $event.target.value); $emit(\'change\', $event.target.value)"><slot /></select>',
  },
  'el-option': { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' },
  'el-input': true,
  'el-input-number': true,
  'el-switch': true,
  'el-slider': true,
  'el-time-select': true,
  'el-upload': true,
  'el-radio-group': { template: '<div><slot /></div>' },
  'el-radio-button': { template: '<button type="button"><slot /></button>' },
  'el-button': {
    props: ['disabled', 'loading'],
    emits: ['click'],
    template: '<button :disabled="disabled || loading" @click="$emit(\'click\', $event)"><slot /></button>',
  },
  'el-table': {
    props: ['data'],
    provide() { return { tableData: () => this.data } },
    template: '<div class="el-table-stub"><slot /></div>',
  },
  'el-table-column': {
    props: ['label', 'prop'],
    inject: ['tableData'],
    template: '<div class="el-col-stub" :data-label="label"><div v-for="(row, i) in (tableData() || [])" :key="i"><slot :row="row" /></div></div>',
  },
  EmptyState: true,
  StockWorkspaceDrawer: defineComponent({
    name: 'StockWorkspaceDrawerStub',
    emits: ['trade-success', 'select-stock', 'update:visible'],
    template: '<div class="drawer-stub" />',
  }),
  StockRiskScoreDrawer: true,
  TradeDialog: defineComponent({
    name: 'TradeDialogStub',
    props: ['visible', 'stock', 'prefillForm'],
    emits: ['success', 'update:visible'],
    template: '<div class="trade-dialog-stub" />',
  }),
  EditCostDialog: true,
  StrategyParamsWorkspace: { template: '<div class="spw-stub" />' },
  OpsWorkspace: { template: '<div class="ops-stub" />' },
}

describe('Wave 5 Batch 5C invariants', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    holdingsService.invalidateHoldingsCache()
    setActivePinia(createPinia())
    mocks.routeState.path = '/holdings'
    mocks.routeState.query = {}
    mocks.routeState.meta = {}
  })

  it('IndustryValuation drops stale summary responses, closes history on level change, and recovers cleanly on 409', async () => {
    const summaryWin3 = deferred<any>()
    const summaryWin10 = deferred<any>()
    const mkRow = (industry: string, pb: number) => ({
      level: 'l2',
      industry,
      parent_l1: '金融',
      anchor_key: industry,
      sample_days: 1000,
      stock_count: 20,
      pb_current: pb,
      pb_p0: 0.4,
      pb_p10: 0.45,
      pb_p20: 0.5,
      pb_p50: 0.6,
      pb_p80: 0.8,
      pb_pct: 15,
      pb_anchor: 0.5,
      pb_anchor_source: 'explicit',
      pe_current: 5,
      pe_p0: 4,
      pe_p10: 4.5,
      pe_p20: 5,
      pe_p50: 6,
      pe_p80: 8,
      pe_pct: 20,
      pe_anchor: 5,
      pe_anchor_source: 'explicit',
    })

    mocks.ivGetSummary
      .mockResolvedValueOnce({ data: { status: 'success', data: { asof_date: '2026-12-01', config_hash: 'h1', items: [mkRow('银行', 0.6)] } } })
      .mockReturnValueOnce(summaryWin3.promise)
      .mockReturnValueOnce(summaryWin10.promise)
      .mockResolvedValue({ data: { status: 'success', data: { asof_date: '2026-12-01', config_hash: 'h2', items: [mkRow('银行', 0.62)] } } })

    mocks.ivGetHistory
      .mockResolvedValueOnce({
        data: {
          status: 'success',
          data: {
            level: 'l2',
            industry: '银行',
            parent_l1: '金融',
            anchor_key: '银行',
            window_years: 10,
            asof_date: '2026-12-01',
            config_hash: 'h1',
            summary: { pb_p0: 0.4, pb_p10: 0.45, pb_p20: 0.5, pb_p50: 0.6, pb_p80: 0.8, pb_anchor: 0.5, pb_current: 0.6, pb_pct: 15 },
            series: [{ trade_date: '2026-12-01', pb: 0.6, pe: 5 }],
          },
        },
      })
      .mockResolvedValueOnce({
        data: {
          status: 'success',
          data: {
            level: 'l2',
            industry: '银行',
            parent_l1: '金融',
            anchor_key: '银行',
            window_years: 10,
            asof_date: '2026-12-01',
            config_hash: 'h2-fresh',
            summary: { pb_p0: 0.4, pb_p10: 0.45, pb_p20: 0.5, pb_p50: 0.6, pb_p80: 0.8, pb_anchor: 0.48, pb_current: 0.6, pb_pct: 15 },
            series: [{ trade_date: '2026-12-01', pb: 0.6, pe: 5 }],
          },
        },
      })

    const wrapper = mount(IndustryValuation, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()

    const vm = wrapper.vm as any
    // Switch window 5 -> 3 (slow), then -> 10 (resolves first)
    vm.windowYears = 3
    await nextTick()
    vm.windowYears = 10
    await nextTick()

    summaryWin10.resolve({ data: { status: 'success', data: { asof_date: '2026-12-01', config_hash: 'h1', items: [mkRow('十年行业', 0.55)] } } })
    await flushPromises()
    expect(wrapper.text()).toContain('十年行业')

    summaryWin3.resolve({ data: { status: 'success', data: { asof_date: '2026-12-01', config_hash: 'h1', items: [mkRow('三年旧行业', 0.9)] } } })
    await flushPromises()
    expect(wrapper.text()).toContain('十年行业')
    expect(wrapper.text()).not.toContain('三年旧行业')

    // Open history, submit anchor receiving 409 -> refreshes summary + history baseline hash
    await wrapper.find('tbody tr.iv-row').trigger('click')
    await flushPromises()
    mocks.msgBoxConfirm.mockResolvedValue('confirm')
    mocks.ivApplyAnchor.mockRejectedValueOnce({ response: { status: 409, data: { detail: '冲突' } } })
    await wrapper.find('.iv-apply-right .action-btn--primary').trigger('click')
    await flushPromises()
    expect(mocks.msgWarning).toHaveBeenCalled()
    expect(vm.historySnapshotHash).toBe('h2-fresh')

    // Switching level closes history dialog & resets stale draft
    vm.level = 'l1'
    await flushPromises()
    expect(vm.historyVisible).toBe(false)
    expect(vm.anchorDraft).toBe(0)
    wrapper.unmount()
  })

  it('HoldingsAnalysis prevents slow pollQuotes full-recompute from overwriting newer post-trade fetchAnalysis and clears l1_industry on back navigation', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [{ id: 'acc-1', name: 'A-01' } as any]
    accountStore.currentAccountId = 'acc-1'

    const pollHoldingsSlow = deferred<any>()
    let holdingsGetCount = 0
    mocks.apiGet.mockImplementation((url: string) => {
      if (url === '/api/analysis/holdings/acc-1') {
        holdingsGetCount++
        if (holdingsGetCount === 1) {
          return Promise.resolve({
            data: {
              status: 'success',
              current_pb_enabled: true,
              cash_balance: 10000,
              effective_total_assets: 20000,
              holdings: [{ ts_code: '600519.SH', name: '成交前', quantity: 100, price: 100, market_value: 10000, industry_l1: '食品饮料', industry: '白酒' }],
            },
          })
        }
        if (holdingsGetCount === 2) return pollHoldingsSlow.promise
        return Promise.resolve({
          data: {
            status: 'success',
            current_pb_enabled: true,
            cash_balance: 5000,
            effective_total_assets: 25000,
            holdings: [{ ts_code: '600036.SH', name: '成交后新仓', quantity: 200, price: 100, market_value: 20000, industry_l1: '银行', industry: '银行' }],
          },
        })
      }
      if (url === '/api/quotes/realtime') {
        return Promise.resolve({ data: { status: 'success', is_a_trading: true, data: { '600519.SH': { price: 101 } } } })
      }
      return Promise.resolve({ data: { status: 'success' } })
    })

    const routeRef = mocks.routeState
    routeRef.query = { l1_industry: '食品饮料' }

    const wrapper = shallowMount(HoldingsAnalysis, {
      global: { directives: { loading: () => {} }, stubs: commonStubs },
    })
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.industryL1Filter).toBe('食品饮料')

    // Clear the 20s cache entry without bumping holdingsRevision so pollQuotes issues a fresh slow HTTP request (#2)
    holdingsService.invalidateHoldingsCache('acc-1')
    const pollPromise = vm.pollQuotes()
    await flushPromises()

    // While pollHoldingsSlow is in flight, a trade completes -> notifyHoldingsChanged + fetchAnalysis(true)
    notifyHoldingsChanged('acc-1')
    await vm.fetchAnalysis(true)
    await flushPromises()
    expect(vm.analysisData.holdings[0].name).toBe('成交后新仓')

    // Slow poll resolves with stale pre-trade holdings -> MUST NOT overwrite post-trade snapshot
    pollHoldingsSlow.resolve({
      data: {
        status: 'success',
        current_pb_enabled: true,
        cash_balance: 10000,
        effective_total_assets: 20000,
        holdings: [{ ts_code: '600519.SH', name: '成交前', quantity: 100, price: 100, market_value: 10000, industry_l1: '食品饮料' }],
      },
    })
    await pollPromise
    await flushPromises()
    expect(vm.analysisData.holdings[0].name).toBe('成交后新仓')

    // Browser back removes l1_industry query param -> clears filter
    routeRef.query = {}
    await flushPromises()
    expect(vm.industryL1Filter).toBe('')
    wrapper.unmount()
  })

  it('HoldingsAnalysis retries onActivated when previous account load failed even if revision equals prior account', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [
      { id: 'acc-1', name: 'A-01' } as any,
      { id: 'acc-2', name: 'A-02' } as any,
    ]
    accountStore.currentAccountId = 'acc-1'

    let acc2Attempts = 0
    mocks.apiGet.mockImplementation((url: string) => {
      if (url === '/api/analysis/holdings/acc-1') {
        return Promise.resolve({
          data: { status: 'success', current_pb_enabled: false, cash_balance: 1000, effective_total_assets: 1000, holdings: [] },
        })
      }
      if (url === '/api/analysis/holdings/acc-2') {
        acc2Attempts++
        if (acc2Attempts === 1) return Promise.reject(new Error('acc-2 timeout'))
        return Promise.resolve({
          data: {
            status: 'success',
            current_pb_enabled: false,
            cash_balance: 2000,
            effective_total_assets: 5000,
            holdings: [{ ts_code: '600036.SH', name: 'B持仓恢复', quantity: 100, price: 30, market_value: 3000 }],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: {} } })
    })

    const active = ref(true)
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, null, active.value ? [h(HoldingsAnalysis)] : [])
      },
    })
    const wrapper = mount(Host, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()

    // Switch to acc-2 (same rev = 0 as acc-1), first load rejects
    accountStore.switchAccount('acc-2')
    await flushPromises()
    expect(acc2Attempts).toBe(1)

    // Leave view and return -> MUST retry acc-2 because lastLoadedAccountId/Rev was not committed for acc-2
    active.value = false
    await flushPromises()
    active.value = true
    await flushPromises()

    expect(acc2Attempts).toBe(2)
    expect((wrapper.findComponent(HoldingsAnalysis).vm as any).analysisData.holdings[0].name).toBe('B持仓恢复')
    wrapper.unmount()
  })

  it('CapitalFlows refreshes same-account list on keep-alive activation after external flow change and retries on error', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [{ id: 'acc-1', name: 'A-01' } as any]
    accountStore.currentAccountId = 'acc-1'

    let calls = 0
    mocks.apiGet.mockImplementation((url: string) => {
      if (url === '/api/accounts-db/acc-1/capital-flows') {
        calls++
        if (calls === 1) return Promise.resolve({ data: { data: [{ id: 1, flow_type: 'DEPOSIT', amount: 1000, date: '2026-12-01' }] } })
        if (calls === 2) return Promise.reject(new Error('network'))
        return Promise.resolve({ data: { data: [{ id: 1, flow_type: 'DEPOSIT', amount: 1000, date: '2026-12-01' }, { id: 2, flow_type: 'DEPOSIT', amount: 2500, date: '2026-12-02' }] } })
      }
      return Promise.resolve({ data: {} })
    })

    const active = ref(true)
    const Host = defineComponent({ setup: () => () => h(KeepAlive, null, active.value ? [h(CapitalFlows)] : []) })
    const wrapper = mount(Host, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()
    expect(calls).toBe(1)

    // Leave, external ImportFlow adds capital flow & bumps revision, return (2nd call fails) -> retries on next activation (3rd call)
    active.value = false
    await flushPromises()
    notifyHoldingsChanged('acc-1')
    active.value = true
    await flushPromises()
    expect(calls).toBe(2)

    active.value = false
    await flushPromises()
    active.value = true
    await flushPromises()
    expect(calls).toBe(3)
    expect(wrapper.text()).toContain('3,500.00')
    wrapper.unmount()
  })

  it('RpsScreener discards out-of-order strategy/account responses and refreshes on drawer trade-success', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [
      { id: 'acc-1', name: 'A-01' } as any,
      { id: 'acc-2', name: 'A-02' } as any,
    ]
    accountStore.currentAccountId = 'acc-1'

    const strat2Slow = deferred<any>()
    const strat3Fast = deferred<any>()
    let screenCalls = 0
    mocks.rpsScreen.mockImplementation((q: any) => {
      screenCalls++
      if (screenCalls === 1) {
        return Promise.resolve({ data: { strategies: [], counts: { s1: 1 }, trade_date: '2026-12-01', data: [{ ts_code: '600519.SH', name: '初始标', industry: '白酒', is_held: true, rps_20: 95 }] } })
      }
      if (q.strategy === 's2' && screenCalls === 2) return strat2Slow.promise
      if (q.strategy === 's3' && screenCalls === 3) return strat3Fast.promise
      return Promise.resolve({ data: { strategies: [], counts: {}, trade_date: '2026-12-02', data: [{ ts_code: '600036.SH', name: '成交后列表', industry: '银行', is_held: true, rps_20: 96 }] } })
    })
    mocks.apiGet.mockResolvedValue({ data: { status: 'success', holdings: [] } })

    const wrapper = mount(RpsScreener, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()

    const vm = wrapper.vm as any
    vm.selectStrategy('s2')
    vm.selectStrategy('s3')
    strat3Fast.resolve({ data: { strategies: [], counts: { s3: 1 }, trade_date: '2026-12-01', data: [{ ts_code: '000001.SZ', name: '最新策略股', industry: '银行', is_held: false, rps_20: 92 }] } })
    await flushPromises()
    expect(vm.rows[0].name).toBe('最新策略股')

    // Slow s2 arrives late -> must NOT overwrite s3
    strat2Slow.resolve({ data: { strategies: [], counts: { s2: 1 }, trade_date: '2026-12-01', data: [{ ts_code: '600000.SH', name: '旧策略股', industry: '银行', is_held: true, rps_20: 90 }] } })
    await flushPromises()
    expect(vm.rows[0].name).toBe('最新策略股')

    // Drawer trade-success reloads screener & holdings
    const prevScreenCalls = screenCalls
    wrapper.findComponent({ name: 'StockWorkspaceDrawerStub' }).vm.$emit('trade-success', 'acc-1')
    await flushPromises()
    expect(screenCalls).toBe(prevScreenCalls + 1)
    expect(vm.rows[0].name).toBe('成交后列表')
    wrapper.unmount()
  })

  it('Portfolio cancels account A async defaults->generate chain when switching to B and blocks stale quick buy', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [
      { id: 'acc-1', name: 'A-01' } as any,
      { id: 'acc-2', name: 'A-02' } as any,
    ]
    accountStore.currentAccountId = 'acc-1'

    const accADefaultsSwitch = deferred<any>()
    const accBDefaults = deferred<any>()
    let defCount = 0
    mocks.pfGetDefaults.mockImplementation((accId: string | null) => {
      defCount++
      if (defCount === 1) {
        return Promise.resolve({ data: { status: 'success', data: { industry_cap: 0.05, account: { id: accId, total_assets: 100000 } } } })
      }
      if (accId === 'acc-1') return accADefaultsSwitch.promise
      return accBDefaults.promise
    })
    mocks.pfGenerate.mockImplementation((body: any) =>
      Promise.resolve({
        data: {
          status: 'success',
          data: [{
            industry: body.account_id === 'acc-2' ? 'B账户银行' : 'A账户白酒',
            ts_code: body.account_id === 'acc-2' ? '600036.SH' : '600519.SH',
            name: body.account_id === 'acc-2' ? '招商银行' : '贵州茅台',
            score: 88.5,
            pb: 0.8, anchor_pb: 0.5, pb_rel: 1.6, pe_ttm: 7, pe_is_loss: false,
            win_prob: 0.85, win_prob_pb: 0.85, alloc_ratio: 0.05, close_price: 35,
            suggested_shares: 100, suggested_amt: 3500, current_mv: 0, gap_amt: 3500, rebalance_status: 'new',
          }],
          summary: { account_comparison: { enabled: true } },
        },
      }),
    )

    const wrapper = mount(Portfolio, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.rows[0].name).toBe('贵州茅台')

    // Switch back to A -> leaves accADefaultsSwitch pending, immediately clear rows & disable quick buy
    accountStore.switchAccount('acc-2')
    await nextTick()
    expect(vm.rows).toEqual([])
    expect(vm.quickBuyDisabled).toBe(true)

    // Switch back to A -> A defaults still pending, then resolve B late (accBDefaults) and A?
    // Actually simulate A switch followed rapidly by B switch: let's switch back to acc-1 then acc-2 right away
    accountStore.switchAccount('acc-1')
    accountStore.switchAccount('acc-2')
    await nextTick()

    // Old acc-1 defaults resolves with 999999 capital -> must be ignored!
    accADefaultsSwitch.resolve({ data: { status: 'success', data: { industry_cap: 0.05, account: { id: 'acc-1', total_assets: 999999 } } } })
    await flushPromises()
    expect(vm.capital).not.toBe(999999)
    expect(mocks.pfGenerate.mock.calls.every((c) => c[0].account_id !== 'acc-1' || c[0].capital !== 999999)).toBe(true)

    accBDefaults.resolve({ data: { status: 'success', data: { industry_cap: 0.04, account: { id: 'acc-2', total_assets: 200000 } } } })
    await flushPromises()
    expect(vm.capital).toBe(200000)
    expect(vm.rows[0].name).toBe('招商银行')
    expect(vm.quickBuyDisabled).toBe(false)

    // StockWorkspaceDrawer trade-success bumps account revision, disables quickBuy during recompute, and regenerates
    const genDeferred = deferred<any>()
    const revBefore = getAccountRevision('acc-2')
    const genCallsBefore = mocks.pfGenerate.mock.calls.length
    mocks.pfGenerate.mockImplementationOnce(() => genDeferred.promise)
    wrapper.findComponent({ name: 'StockWorkspaceDrawerStub' }).vm.$emit('trade-success', 'acc-2')
    await nextTick()
    expect(getAccountRevision('acc-2')).toBe(revBefore + 1)
    expect(vm.quickBuyDisabled).toBe(true)
    await flushPromises()
    expect(mocks.pfGenerate.mock.calls.length).toBe(genCallsBefore + 1)

    genDeferred.resolve({
      data: {
        status: 'success',
        data: [{
          industry: 'B账户银行', ts_code: '600036.SH', name: '招商银行(成交后)',
          score: 88.5, pb: 0.8, anchor_pb: 0.5, pb_rel: 1.6, pe_ttm: 7, pe_is_loss: false,
          win_prob: 0.85, win_prob_pb: 0.85, alloc_ratio: 0.05, close_price: 35,
          suggested_shares: 80, suggested_amt: 2800, current_mv: 700, gap_amt: 2800, rebalance_status: 'underweight',
        }],
        summary: { account_comparison: { enabled: true } },
      },
    })
    await flushPromises()
    expect(vm.rows[0].name).toBe('招商银行(成交后)')
    expect(vm.quickBuyDisabled).toBe(false)
    wrapper.unmount()
  })

  it('Portfolio preserves initial auto-generate intent when rapid mount switches A -> B -> A -> B occur before first defaults resolve', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [
      { id: 'acc-1', name: 'A-01' } as any,
      { id: 'acc-2', name: 'A-02' } as any,
    ]
    accountStore.currentAccountId = 'acc-1'

    const accADefaults = deferred<any>()
    const accBDefaults = deferred<any>()
    mocks.pfGetDefaults.mockImplementation((accId: string | null) =>
      accId === 'acc-1' ? accADefaults.promise : accBDefaults.promise,
    )
    mocks.pfGenerate.mockImplementation((body: any) =>
      Promise.resolve({
        data: {
          status: 'success',
          data: [{
            industry: '终态银行', ts_code: '600036.SH', name: '最终账户B股票',
            score: 90, pb: 0.7, anchor_pb: 0.5, pb_rel: 1.4, pe_ttm: 6, pe_is_loss: false,
            win_prob: 0.9, win_prob_pb: 0.9, alloc_ratio: 0.05, close_price: 35,
            suggested_shares: 100, suggested_amt: 3500, current_mv: 0, gap_amt: 3500, rebalance_status: 'new',
          }],
          summary: { account_comparison: { enabled: true, account_id: body.account_id } },
        },
      }),
    )

    const wrapper = mount(Portfolio, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    const vm = wrapper.vm as any

    // Switch A -> B -> A -> B while initial acc-1 defaults is still in flight
    accountStore.switchAccount('acc-2')
    accountStore.switchAccount('acc-1')
    accountStore.switchAccount('acc-2')
    await nextTick()

    accADefaults.resolve({ data: { status: 'success', data: { industry_cap: 0.05, account: { id: 'acc-1', total_assets: 111111 } } } })
    await flushPromises()
    expect(mocks.pfGenerate).not.toHaveBeenCalled()

    accBDefaults.resolve({ data: { status: 'success', data: { industry_cap: 0.04, account: { id: 'acc-2', total_assets: 250000 } } } })
    await flushPromises()

    expect(mocks.pfGenerate).toHaveBeenCalledTimes(1)
    expect(mocks.pfGenerate.mock.calls[0]?.[0]).toMatchObject({ account_id: 'acc-2', capital: 250000 })
    expect(vm.rows[0].name).toBe('最终账户B股票')
    expect(vm.quickBuyDisabled).toBe(false)
    wrapper.unmount()
  })

  it('Portfolio invalidates in-flight pre-trade generation when trade completes and keeps quick buy disabled if post-trade defaults fail', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [{ id: 'acc-1', name: 'A-01' } as any]
    accountStore.currentAccountId = 'acc-1'

    const stalePreTradeGen = deferred<any>()
    let genCount = 0
    let defaultsCount = 0
    mocks.pfGetDefaults.mockImplementation(() => {
      defaultsCount++
      if (defaultsCount === 1) {
        return Promise.resolve({ data: { status: 'success', data: { industry_cap: 0.05, account: { id: 'acc-1', total_assets: 100000 } } } })
      }
      // Post-trade getDefaults fails
      return Promise.reject(new Error('defaults unavailable'))
    })
    mocks.pfGenerate.mockImplementation(() => {
      genCount++
      if (genCount === 1) {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [{
              industry: '白酒', ts_code: '600519.SH', name: '初始方案',
              score: 90, pb: 0.7, anchor_pb: 0.5, pb_rel: 1.4, pe_ttm: 6, pe_is_loss: false,
              win_prob: 0.9, win_prob_pb: 0.9, alloc_ratio: 0.05, close_price: 100,
              suggested_shares: 100, suggested_amt: 10000, current_mv: 0, gap_amt: 10000, rebalance_status: 'new',
            }],
            summary: { account_comparison: { enabled: true } },
          },
        })
      }
      return stalePreTradeGen.promise
    })

    const wrapper = mount(Portfolio, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()
    const vm = wrapper.vm as any
    expect(vm.rows[0].name).toBe('初始方案')
    expect(vm.quickBuyDisabled).toBe(false)

    // Start a slow pre-trade generation request (#2)
    const genPromise = vm.generatePlan()
    await flushPromises()
    mocks.msgSuccess.mockClear()
    mocks.msgError.mockClear()

    // While slow generation (#2) is in flight, complete a trade on acc-1, and post-trade getDefaults fails
    wrapper.findComponent({ name: 'StockWorkspaceDrawerStub' }).vm.$emit('trade-success', 'acc-1')
    await flushPromises()
    expect(vm.quickBuyDisabled).toBe(true)
    expect(mocks.msgError).toHaveBeenCalled()

    // Now the stale pre-trade generation (#2) resolves successfully -> MUST NOT commit or re-enable quickBuy!
    stalePreTradeGen.resolve({
      data: {
        status: 'success',
        data: [{
          industry: '白酒', ts_code: '600519.SH', name: '成交前旧方案',
          score: 90, pb: 0.7, anchor_pb: 0.5, pb_rel: 1.4, pe_ttm: 6, pe_is_loss: false,
          win_prob: 0.9, win_prob_pb: 0.9, alloc_ratio: 0.05, close_price: 100,
          suggested_shares: 100, suggested_amt: 10000, current_mv: 0, gap_amt: 10000, rebalance_status: 'new',
        }],
        summary: { account_comparison: { enabled: true } },
      },
    })
    await genPromise
    await flushPromises()

    expect(vm.rows[0].name).toBe('初始方案')
    expect(mocks.msgSuccess).not.toHaveBeenCalled()
    expect(vm.quickBuyDisabled).toBe(true)
    wrapper.unmount()
  })

  it('Portfolio keeps quick buy disabled after trade when compareAccount was unchecked without regenerating, and on cross-page activation defaults error', async () => {
    const accountStore = useAccountStore()
    accountStore.accounts = [{ id: 'acc-1', name: 'A-01' } as any]
    accountStore.currentAccountId = 'acc-1'

    let defaultsCalls = 0
    let defaultsMode: 'ok' | 'business_error' | 'reject' = 'ok'
    mocks.pfGetDefaults.mockImplementation(() => {
      defaultsCalls++
      if (defaultsCalls === 1) {
        return Promise.resolve({ data: { status: 'success', data: { industry_cap: 0.05, account: { id: 'acc-1', total_assets: 100000 } } } })
      }
      if (defaultsMode === 'reject') return Promise.reject(new Error('network error'))
      if (defaultsMode === 'business_error') return Promise.resolve({ data: { status: 'error', message: 'defaults error' } })
      return Promise.resolve({ data: { status: 'success', data: { industry_cap: 0.05, account: { id: 'acc-1', total_assets: 100000 } } } })
    })
    mocks.pfGenerate.mockResolvedValue({
      data: {
        status: 'success',
        data: [{
          industry: '白酒', ts_code: '600519.SH', name: '对比方案股',
          score: 90, pb: 0.7, anchor_pb: 0.5, pb_rel: 1.4, pe_ttm: 6, pe_is_loss: false,
          win_prob: 0.9, win_prob_pb: 0.9, alloc_ratio: 0.05, close_price: 100,
          suggested_shares: 100, suggested_amt: 10000, current_mv: 0, gap_amt: 10000, rebalance_status: 'new',
        }],
        summary: { account_comparison: { enabled: true } },
      },
    })

    const active = ref(true)
    const Host = defineComponent({
      setup() {
        return () => h(KeepAlive, null, active.value ? [h(Portfolio)] : [])
      },
    })
    const wrapper = mount(Host, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()

    const pfWrapper = wrapper.findComponent(Portfolio)
    const vm = pfWrapper.vm as any
    expect(vm.quickBuyDisabled).toBe(false)

    // Case 1: uncheck compareAccount WITHOUT regenerating, then drawer trade completes while getDefaults returns status: 'error'
    vm.compareAccount = false
    defaultsMode = 'business_error'
    mocks.msgError.mockClear()
    pfWrapper.findComponent({ name: 'StockWorkspaceDrawerStub' }).vm.$emit('trade-success', 'acc-1')
    await flushPromises()
    expect(mocks.msgError).toHaveBeenCalled()
    expect(vm.quickBuyDisabled).toBe(true)

    // Restore valid plan before cross-page keep-alive test
    vm.compareAccount = true
    defaultsMode = 'ok'
    await vm.generatePlan()
    await flushPromises()
    expect(vm.quickBuyDisabled).toBe(false)

    // Case 2: cross-page trade bumps revision while Portfolio is deactivated, then reactivating fails getDefaults (reject)
    active.value = false
    await flushPromises()
    notifyHoldingsChanged('acc-1')
    defaultsMode = 'reject'
    mocks.msgError.mockClear()
    active.value = true
    await flushPromises()
    expect(mocks.msgError).toHaveBeenCalled()
    expect(vm.quickBuyDisabled).toBe(true)

    wrapper.unmount()
  })

  it('OpsWorkspace surfaces partial and full refresh failures honestly instead of reporting 存储健康 / 运维状态已刷新', async () => {
    let failHealth = false
    let failAll = false
    mocks.apiGet.mockImplementation((url: string) => {
      if (failAll) return Promise.reject(new Error('503'))
      if (failHealth && url === '/api/system/data-health') return Promise.reject(new Error('health down'))
      if (url === '/api/market/source-status') return Promise.resolve({ data: { status: 'success', data: { enabled: true, ready: true, as_of: '2026-12-01' } } })
      if (url === '/api/system/data-health') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: {
              market_db: { exists: true, size_mb: 100 },
              reference_db: { exists: true, size_mb: 10, tables: { fx_rates: 1 } },
              user_data_db: { exists: true, size_mb: 2, tables: { accounts: 1 } },
              csv_files: {},
              etl_status: 'idle',
            },
          },
        })
      }
      if (url === '/api/system/scheduler-config') return Promise.resolve({ data: { status: 'success', data: {} } })
      if (url === '/api/system/logs') return Promise.resolve({ data: { status: 'success', data: [] } })
      return Promise.resolve({ data: { status: 'success', data: {} } })
    })
    mocks.settingsGetAll.mockResolvedValue({ data: { status: 'success', data: {} } })
    mocks.settingsGet.mockResolvedValue({ data: { status: 'success', value: '{}' } })

    const wrapper = mount(OpsWorkspace, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()
    expect(wrapper.text()).toContain('存储健康')

    // Partial failure on refresh -> warning + stale indicator (no 存储健康 / no ElMessage.success)
    failHealth = true
    await wrapper.find('button.ops-link-btn').trigger('click')
    await flushPromises()
    expect(mocks.msgSuccess).not.toHaveBeenCalled()
    expect(mocks.msgWarning).toHaveBeenCalled()
    expect(wrapper.text()).toContain('刷新失败(旧数据)')
    expect(wrapper.text()).toContain('读取异常')

    // Full failure -> error toast
    failAll = true
    mocks.msgWarning.mockClear()
    await wrapper.find('button.ops-link-btn').trigger('click')
    await flushPromises()
    expect(mocks.msgError).toHaveBeenCalled()
    wrapper.unmount()
  })

  it('OpsWorkspace does not report 运维状态已刷新 when a switched log request fails before superseded refresh log returns', async () => {
    const slowAppLog = deferred<any>()
    const failEtlLog = deferred<any>()
    let logCall = 0
    mocks.apiGet.mockImplementation((url: string) => {
      if (url === '/api/market/source-status') return Promise.resolve({ data: { status: 'success', data: { enabled: true, ready: true, as_of: '2026-12-01' } } })
      if (url === '/api/system/data-health') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: {
              market_db: { exists: true, size_mb: 100 },
              reference_db: { exists: true, size_mb: 10, tables: { fx_rates: 1 } },
              user_data_db: { exists: true, size_mb: 2, tables: { accounts: 1 } },
              csv_files: {},
              etl_status: 'idle',
            },
          },
        })
      }
      if (url === '/api/system/scheduler-config') return Promise.resolve({ data: { status: 'success', data: {} } })
      if (url === '/api/system/logs') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [
              { name: 'app.log', size_kb: 10, modified: '2026-12-01 10:00' },
              { name: 'etl.log', size_kb: 20, modified: '2026-12-01 11:00' },
            ],
          },
        })
      }
      if (url.startsWith('/api/system/logs/')) {
        logCall++
        if (logCall === 1) {
          return Promise.resolve({ data: { status: 'success', lines: ['init\n'], truncated: false } })
        }
        if (url.endsWith('/app.log')) return slowAppLog.promise
        return failEtlLog.promise
      }
      return Promise.resolve({ data: { status: 'success', data: {} } })
    })
    mocks.settingsGetAll.mockResolvedValue({ data: { status: 'success', data: {} } })
    mocks.settingsGet.mockResolvedValue({ data: { status: 'success', value: '{}' } })

    const wrapper = mount(OpsWorkspace, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()
    mocks.msgSuccess.mockClear()
    mocks.msgWarning.mockClear()

    // Trigger top-level refresh -> waits on slowAppLog
    const refreshBtn = wrapper.find('button.ops-link-btn')
    await refreshBtn.trigger('click')
    await flushPromises()

    // While slowAppLog is in flight, switch log select to etl.log
    const logSelect = wrapper.find('select.ops-log-select')
    await logSelect.setValue('etl.log')
    await flushPromises()

    // Newer etl.log request rejects first, THEN older slowAppLog resolves
    failEtlLog.reject(new Error('etl log read error'))
    await flushPromises()
    slowAppLog.resolve({ data: { status: 'success', lines: ['stale app log\n'], truncated: false } })
    await flushPromises()

    expect(mocks.msgSuccess).not.toHaveBeenCalled()
    expect(mocks.msgWarning).toHaveBeenCalled()
    expect(wrapper.text()).toContain('日志内容')
    wrapper.unmount()
  })

  it('SystemSettings syncs URL route on tab switch and reactive route changes', async () => {
    mocks.routeState.path = '/system-settings'
    mocks.routeState.meta = { settingsTab: 'strategy' }
    const routeRef = mocks.routeState

    const wrapper = mount(SystemSettings, { global: { directives: { loading: () => {} }, stubs: commonStubs } })
    await flushPromises()

    const tabs = wrapper.findAll('button.ss-hat-tab')
    await tabs[1]!.trigger('click')
    expect(mocks.routerPush).toHaveBeenCalledWith('/system-settings/ops')

    routeRef.path = '/system-settings/ops'
    routeRef.meta = { settingsTab: 'ops' }
    await flushPromises()
    await tabs[0]!.trigger('click')
    expect(mocks.routerPush).toHaveBeenCalledWith('/system-settings')
    wrapper.unmount()
  })
})
