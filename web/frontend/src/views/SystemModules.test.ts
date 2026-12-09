import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import AccountManagement from './AccountManagement.vue'
import BrokerManagement from './BrokerManagement.vue'
import SystemSettings from './SystemSettings.vue'
import StrategyParamsWorkspace from '../components/settings/StrategyParamsWorkspace.vue'
import OpsWorkspace from '../components/settings/OpsWorkspace.vue'

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
  settingsGetAll: vi.fn(),
  settingsGet: vi.fn(),
  settingsUpdate: vi.fn(),
  settingsUpdateAll: vi.fn(),
  settingsGetScoringConfig: vi.fn(),
  settingsUpdateScoringConfig: vi.fn(),
  settingsGetFxRatesStatus: vi.fn(),
  opsSave: vi.fn().mockResolvedValue(true),
  opsReset: vi.fn(),
  fetchAccountsStore: vi.fn(),
  switchAccount: vi.fn(),
  routerPush: vi.fn(),
  routePath: '/system-settings',
  routeMeta: {} as Record<string, any>,
}))

const messages = vi.hoisted(() => ({
  success: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
}))

vi.mock('../api', () => ({
  default: {
    get: mocks.get,
    post: mocks.post,
    put: mocks.put,
    delete: mocks.delete,
  },
  userMessage: (_e: any, fallback: string) => fallback,
}))

vi.mock('../services/settings', () => ({
  settingsService: {
    getAll: mocks.settingsGetAll,
    get: mocks.settingsGet,
    update: mocks.settingsUpdate,
    updateAll: mocks.settingsUpdateAll,
    getScoringConfig: mocks.settingsGetScoringConfig,
    updateScoringConfig: mocks.settingsUpdateScoringConfig,
    getFxRatesStatus: mocks.settingsGetFxRatesStatus,
  },
}))

vi.mock('../stores/account', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../stores/account')>()
  return {
    ...actual,
    useAccountStore: () => ({
      fetchAccounts: mocks.fetchAccountsStore,
      applyAccountsSnapshot: mocks.fetchAccountsStore,
      switchAccount: mocks.switchAccount,
    }),
  }
})

vi.mock('vue-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue-router')>()
  return {
    ...actual,
    useRouter: () => ({
      push: mocks.routerPush,
    }),
    useRoute: () => ({
      path: mocks.routePath,
      meta: mocks.routeMeta,
    }),
  }
})

vi.mock('element-plus', () => ({
  ElMessage: messages,
  ElMessageBox: { confirm: vi.fn().mockResolvedValue('confirm') },
}))

const baseStubs = {
  'el-table': { props: ['data'], template: '<div><slot /></div>' },
  'el-table-column': { template: '<div />' },
  'el-dialog': { props: ['modelValue', 'title'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
  'el-form': { template: '<form><slot /></form>' },
  'el-form-item': { template: '<div><slot /></div>' },
  'el-input': { template: '<input />' },
  'el-input-number': { template: '<input />' },
  'el-select': { template: '<select><slot /></select>' },
  'el-option': { template: '<option />' },
  'el-slider': { template: '<input type="range" />' },
  'el-switch': { props: ['modelValue'], emits: ['update:modelValue'], template: '<input type="checkbox" :checked="modelValue" @change="$emit(\'update:modelValue\', $event.target.checked)" />' },
  'el-time-select': { props: ['modelValue', 'disabled'], emits: ['update:modelValue'], template: '<input :value="modelValue" :disabled="disabled" @input="$emit(\'update:modelValue\', $event.target.value)" />' },
  'el-radio-group': { props: ['modelValue'], template: '<div><slot /></div>' },
  'el-radio-button': { template: '<button type="button"><slot /></button>' },
  'el-upload': { template: '<div><slot /></div>' },
  'el-button': { template: '<button type="button" @click="$emit(\'click\')"><slot /></button>' },
  'el-tag': { template: '<span><slot /></span>' },
  'el-icon': { template: '<i />' },
  'el-date-picker': { template: '<input />' },
  'el-alert': { props: ['title'], template: '<div>{{ title }}<slot /></div>' },
  EmptyState: { template: '<div />' },
  StrategyParamsWorkspace: { template: '<div class="panel-strategy-workspace">StrategyWorkspace</div>' },
  OpsWorkspace: {
    template: '<div class="panel-ops-workspace">OpsWorkspace</div>',
    setup(_: any, { expose }: any) {
      expose({
        hasChanges: false,
        changeCount: 0,
        loading: false,
        saving: false,
        save: mocks.opsSave,
        reset: mocks.opsReset,
      })
      return {}
    },
  },
  AppearancePanel: { template: '<div class="panel-appearance">Appearance</div>' },
}

describe('System modules unified topbar & design', () => {
  let centerSlot: HTMLDivElement
  let rightSlot: HTMLDivElement

  beforeEach(() => {
    centerSlot = document.createElement('div')
    centerSlot.id = 'header-center-slot'
    rightSlot = document.createElement('div')
    rightSlot.id = 'header-right-slot'
    document.body.appendChild(centerSlot)
    document.body.appendChild(rightSlot)
    mocks.routePath = '/system-settings'
    mocks.routeMeta = {}
  })

  afterEach(() => {
    vi.resetAllMocks()
    centerSlot.remove()
    rightSlot.remove()
  })

  it('AccountManagement teleports unified actions to topbar and renders 5-card KPI summary', async () => {
    mocks.get.mockImplementation((url: string) => {
      if (url === '/api/accounts-db') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [
              {
                id: 'acc-1',
                name: 'A-01',
                broker_id: 1,
                broker_name: '平安证券',
                net_invested: 100000,
                holdings_value: 80000,
                cash_balance: 30000,
                total_assets: 110000,
                profit: 10000,
                profit_ratio: '10.00',
              },
            ],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: [{ id: 1, name: '平安证券' }] } })
    })

    const wrapper = mount(AccountManagement, {
      global: { directives: { loading: () => {} }, stubs: baseStubs },
    })
    await flushPromises()

    expect(centerSlot.textContent).toContain('已选账户：A-01')
    const btns = Array.from(rightSlot.querySelectorAll('button.action-btn')).map(b => b.textContent?.trim())
    expect(btns).toEqual(['资金流水', '编辑', '删除', '刷新', '+ 新增账户'])
    expect(wrapper.text()).toContain('共 1 个账户')
    expect(wrapper.text()).toContain('整体仓位 72.7%')
    expect(wrapper.findAll('.dcs-kpi-card')).toHaveLength(3)

    const flowBtn = rightSlot.querySelector('button.action-btn') as HTMLButtonElement
    flowBtn.click()
    expect(mocks.switchAccount).toHaveBeenCalledWith('acc-1')
    expect(mocks.routerPush).toHaveBeenCalledWith('/capital-flows')
    wrapper.unmount()
  })

  it('BrokerManagement teleports unified actions and displays linked account counts', async () => {
    mocks.get.mockResolvedValue({
      data: {
        status: 'success',
        data: [
          {
            id: 1,
            name: '平安证券',
            commission_rate: 0.00025,
            min_commission: 5,
            stamp_tax_rate: 0.0005,
            transfer_fee_rate: 0.00001,
            account_count: 3,
          },
          {
            id: 2,
            name: '华林证券',
            commission_rate: 0.00015,
            min_commission: 5,
            stamp_tax_rate: 0.0005,
            transfer_fee_rate: 0.00001,
            account_count: 0,
          },
        ],
      },
    })

    const wrapper = mount(BrokerManagement, {
      global: { directives: { loading: () => {} }, stubs: baseStubs },
    })
    await flushPromises()

    expect(centerSlot.textContent).toContain('已选券商：平安证券')
    const btns = Array.from(rightSlot.querySelectorAll('button.action-btn')).map(b => b.textContent?.trim())
    expect(btns).toEqual(['编辑', '删除', '刷新', '+ 新增券商'])
    expect(wrapper.text()).toContain('家券商')
    expect(wrapper.text()).toContain('个账户')
    expect(wrapper.text()).toContain('0.015%')
    expect(wrapper.text()).toContain('华林证券')
    expect(wrapper.findAll('.dcs-kpi-card')).toHaveLength(3)
    wrapper.unmount()
  })

  it('router resolves /system-settings and all sub-paths without 404 NotFound', async () => {
    const actualRouter = await vi.importActual<typeof import('../router')>('../router')
    const router = actualRouter.default
    for (const [path, expectedTab] of [
      ['/system-settings', 'strategy'],
      ['/system-settings/strategy', 'strategy'],
      ['/system-settings/ops', 'ops'],
    ] as const) {
      const resolved = router.resolve(path)
      expect(resolved.name).not.toBe('NotFound')
      expect(resolved.meta.settingsTab).toBe(expectedTab)
    }
  })

  it('SystemSettings renders top capsule tabs and saves active tab from top-right action button', async () => {
    mocks.routePath = '/system-settings/ops'
    mocks.routeMeta = { settingsTab: 'ops' }
    mocks.settingsGetAll.mockResolvedValue({
      data: {
        status: 'success',
        data: {
          pb_bottom: { value: '1.0' },
          pb_average: { value: '2.5' },
          max_position: { value: '0.95' },
          etl_source: { value: 'akshare' },
          industry_source: { value: 'pytdx3' },
          theme: { value: 'dark' },
          font_size: { value: 'normal' },
        },
      },
    })
    mocks.settingsUpdateAll.mockResolvedValue({ data: { status: 'success' } })

    const wrapper = mount(SystemSettings, {
      global: { directives: { loading: () => {} }, stubs: baseStubs },
    })
    await flushPromises()

    const tabBtns = Array.from(centerSlot.querySelectorAll('button.ss-hat-tab'))
    expect(tabBtns.map(b => b.textContent?.trim())).toEqual(['策略参数', '数据与运维'])
    expect(tabBtns[1]?.classList.contains('active')).toBe(true)

    const saveBtn = rightSlot.querySelector('button.action-btn--primary') as HTMLButtonElement
    expect(saveBtn.textContent?.trim()).toBe('保存运维配置')
    saveBtn.click()
    await flushPromises()

    expect(mocks.opsSave).toHaveBeenCalledTimes(1)

    // Switch to 策略参数 tab
    ;(tabBtns[0] as HTMLButtonElement).click()
    await flushPromises()
    expect(saveBtn.textContent?.trim()).toBe('保存策略参数')
    wrapper.unmount()
  })

  it('OpsWorkspace renders 3 KPI cards, scheduler runtime status, storage health, independent logs, and tracks dirty changes', async () => {
    mocks.get.mockImplementation((url: string) => {
      if (url === '/api/market/source-status') {
        return Promise.resolve({
          data: { status: 'success', data: { enabled: true, ready: true, as_of: '2026-11-25', backup_ready: true } },
        })
      }
      if (url === '/api/system/data-health') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: {
              market_db: {
                exists: true,
                size_mb: 11250.5,
                daily_price_earliest: '1990-12-19',
                daily_price_latest: '2026-11-25',
                daily_price_stocks: 5573,
                market_valuation_latest: '2026-11-25',
                market_valuation_stocks: 5226,
                stock_rps_latest: '2026-11-25',
              },
              user_data_db: {
                exists: true,
                size_mb: 8.5,
                tables: { accounts: 8, holdings: 401 },
              },
              reference_db: {
                exists: true,
                size_mb: 105.2,
                tables: { industry_valuation_daily: 784805, fx_rates: 2002 },
              },
              csv_files: {
                'stock_industry_base.csv': { exists: true, size_kb: 420.1, modified: '2026-11-25 18:37' },
              },
              canonical_mode: true,
              pending_restore: false,
              etl_status: 'idle',
            },
          },
        })
      }
      if (url === '/api/system/scheduler-config') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: {
              market_update: {
                name: '行情数据入库',
                description: '收盘后拉取日线数据写入 market.db',
                hour: 17,
                minute: 0,
                enabled: true,
                last_run: { time: '17:00', status: 'ok', detail: '正式库当日行情已验收' },
                next_run: '2026-11-26 17:00',
              },
              ai_briefing: {
                name: 'AI 持仓简报',
                description: 'AI 扫描所有持仓股票',
                hour: 18,
                minute: 30,
                enabled: false,
                last_run: null,
                next_run: null,
              },
            },
          },
        })
      }
      if (url === '/api/system/logs') {
        return Promise.resolve({
          data: {
            status: 'success',
            data: [{ name: 'scheduler_factor_20261125.log', size_kb: 0.2, modified: '2026-11-25 17:35' }],
          },
        })
      }
      if (url === '/api/system/logs/scheduler_factor_20261125.log') {
        return Promise.resolve({
          data: {
            status: 'success',
            total_lines: 2,
            lines: ['[INFO] start\n', '[INFO] done\n'],
          },
        })
      }
      return Promise.resolve({ data: { status: 'success', data: {} } })
    })
    mocks.settingsGetAll.mockResolvedValue({
      data: { status: 'success', data: { etl_source: { value: 'akshare' }, industry_source: { value: 'pytdx3' } } },
    })
    mocks.settingsGet.mockResolvedValue({
      data: { status: 'success', value: JSON.stringify({ BUY: ['买入'] }) },
    })
    mocks.put.mockResolvedValue({ data: { status: 'success' } })

    const wrapper = mount(OpsWorkspace, {
      global: { directives: { loading: () => {} }, stubs: baseStubs },
    })
    await flushPromises()

    expect(wrapper.findAll('.dcs-kpi-card')).toHaveLength(3)
    expect(wrapper.text()).toContain('2026-11-25')
    expect(wrapper.text()).toContain('每日自动化流水线状态')
    expect(wrapper.text()).toContain('行情数据入库')
    expect(wrapper.text()).toContain('正式库当日行情已验收')
    expect(wrapper.text()).toContain('公共基础库')
    expect(wrapper.text()).toContain('reference_data.db')
    expect(wrapper.text()).toContain('scheduler_factor_20261125.log')
    expect(wrapper.text()).toContain('[INFO] done')
    expect(wrapper.vm.hasChanges).toBe(false)
    wrapper.unmount()
  })

  it('StrategyParamsWorkspace renders 3 KPI cards, visual panels without raw YAML editor, and supports PB/PE anchor switching', async () => {
    mocks.settingsGetAll.mockResolvedValue({
      data: {
        status: 'success',
        data: {
          pb_bottom: { value: '1.3' },
          pb_average: { value: '2.5' },
          max_position: { value: '0.95' },
          hkd_cny_rate: { value: '0.9150' },
        },
      },
    })
    mocks.settingsGetScoringConfig.mockResolvedValue({
      data: {
        status: 'success',
        data: {
          weights: { pb: 0.4, pe_ttm: 0.4, distance_from_1y_low: 0.2 },
          min_total_score: 70,
          pb: {
            anchor_default: 1.0,
            tiers: [{ delta: 0, score: 100 }],
            else_score: 25,
            anchors_by_industry: { 全国性银行: 0.5 },
          },
          pe_ttm: {
            anchor_default: 8.0,
            tiers: [{ delta: 0, score: 100 }],
            else_score: 25,
            anchors_by_industry: { 全国性银行: 5.0 },
          },
          distance_from_1y_low: {
            buckets: [{ max: 3, score: 100 }],
            else_score: 25,
          },
          negatives: {
            treat_missing_as_pass: true,
            debt_ratio_condition: 'below_industry_median',
            goodwill_max_pct: 30,
            pledge_max_pct: 30,
          },
          exclusions: {
            exclude_if_st_in_name: true,
            min_price: 0,
            min_market_cap: 0,
          },
          major_events_keywords: ['退市', '造假'],
          industries: [
            {
              l1: '金融',
              children: [
                {
                  l2: '全国性银行',
                  anchor_key: '全国性银行',
                  pb_anchor: 0.5,
                  pb_source: 'explicit',
                  pe_anchor: 5.0,
                  pe_source: 'explicit',
                },
              ],
            },
          ],
          industry_warning: '',
        },
      },
    })
    mocks.get.mockResolvedValue({ data: { status: 'success', data: { pb: 1.5 } } })
    mocks.settingsGetFxRatesStatus.mockResolvedValue({
      data: {
        status: 'success',
        data: {
          pair: 'HKDCNY',
          effective_rate: 0.85,
          source: 'sse',
          total_days: 2000,
          latest_settle: { trade_date: '20261124', buy: 0.84999, sell: 0.85001, mid: 0.85, updated_at: null },
          latest_ref: null,
        },
      },
    })

    const wrapper = mount(StrategyParamsWorkspace, {
      global: { directives: { loading: () => {} }, stubs: baseStubs },
    })
    await flushPromises()

    expect(wrapper.findAll('.dcs-kpi-card')).toHaveLength(3)
    expect(wrapper.text()).toContain('全局仓位基准')
    expect(wrapper.text()).toContain('打分模型权重与优选池门槛')
    expect(wrapper.text()).toContain('股票排雷')
    expect(wrapper.text()).toContain('行业估值锚点')
    expect(wrapper.text()).toContain('上交所港股通结算汇率 0.85000')
    expect(wrapper.text()).not.toContain('YAML 原文编辑')
    expect(wrapper.text()).toContain('全国性银行')
    expect(wrapper.text()).toContain('79.2%')
    expect(wrapper.findAll('.spw-l1-card')).toHaveLength(1)
    expect(wrapper.findAll('input.spw-num-input').length).toBeGreaterThanOrEqual(2)
    wrapper.unmount()
  })
})
