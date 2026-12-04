import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import IndustryClassification from './IndustryClassification.vue'

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  syncIndustry: vi.fn(),
  pullWindowsIndustry: vi.fn(),
  getSyncIndustryStatus: vi.fn(),
  getInconStatus: vi.fn(),
  getIndustrySyncReport: vi.fn(),
  confirmUnknownIndustryCodes: vi.fn(),
  uploadIndustryMapping: vi.fn(),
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
  },
}))

vi.mock('../services/system', () => ({
  systemService: {
    syncIndustry: mocks.syncIndustry,
    pullWindowsIndustry: mocks.pullWindowsIndustry,
    getSyncIndustryStatus: mocks.getSyncIndustryStatus,
    getInconStatus: mocks.getInconStatus,
    getIndustrySyncReport: mocks.getIndustrySyncReport,
    confirmUnknownIndustryCodes: mocks.confirmUnknownIndustryCodes,
    uploadIndustryMapping: mocks.uploadIndustryMapping,
  },
}))

vi.mock('element-plus', () => ({ ElMessage: messages }))

const mountOptions = {
  global: {
    directives: { loading: () => {} },
    stubs: {
      'el-select': { props: ['modelValue'], template: '<select><slot /></select>' },
      'el-option': { template: '<option />' },
      'el-input': { props: ['modelValue'], template: '<input />' },
      'el-table': { props: ['data'], template: '<div><slot /></div>' },
      'el-table-column': { template: '<div />' },
      'el-pagination': { template: '<div />' },
    },
  },
}

const alignedPayload = (overrides: Record<string, any> = {}) => ({
  status: 'success',
  data: [
    {
      ts_code: '000001.SZ',
      name: '平安银行',
      tdx_l1: '银行',
      tdx_l2: '全国性银行',
      tdx_l3: '股份制银行',
      anchor_industry: '全国性银行',
      list_date: '19910403',
    },
  ],
  total: 1,
  total_all: 5203,
  l1_counts: { 银行: 42 },
  l2_counts: { 全国性银行: 15 },
  synced_at: '2026-04-09 15:51:46',
  market_alignment: {
    available: true,
    latest_trade_date: '2026-11-24',
    synced_at: '2026-04-09 15:51:46',
    industry_count: 5203,
    market_active_count: 5224,
    data_center_union_count: 5245,
    aligned: false,
    missing_new_count: 42,
    missing_new_samples: [{ ts_code: '001381.SZ', name: '皇冠新材' }],
    stale_delisted_count: 21,
    stale_delisted_samples: [{ ts_code: '300344.SZ', name: '立方退' }],
    pending_ipo_count: 0,
    pending_ipo_samples: [],
  },
  ...overrides,
})

describe('IndustryClassification.vue', () => {
  let centerSlot: HTMLDivElement
  let rightSlot: HTMLDivElement

  beforeEach(() => {
    vi.useFakeTimers()
    centerSlot = document.createElement('div')
    centerSlot.id = 'header-center-slot'
    rightSlot = document.createElement('div')
    rightSlot.id = 'header-right-slot'
    document.body.appendChild(centerSlot)
    document.body.appendChild(rightSlot)

    mocks.getInconStatus.mockResolvedValue({
      data: {
        exists: true,
        source: 'windows_auto',
        size_kb: 66.0,
        modified: '2026-11-24 18:00',
        rshy_counts: { l1: 30, l2: 128, l3: 313 },
        tdxhy_cfg: { exists: true, size_kb: 147.1, row_count: 5670 },
        overrides_count: 0,
      },
    })
    mocks.getIndustrySyncReport.mockResolvedValue({
      data: { status: 'success', data: { exists: false, unknown_codes: [], changes: [], added_count: 0, removed_count: 0, changed_count: 0 } },
    })
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.resetAllMocks()
    centerSlot.remove()
    rightSlot.remove()
  })

  it('teleports unified action buttons into global top header slots and shows alignment alert', async () => {
    mocks.get.mockResolvedValue({ data: alignedPayload() })
    const wrapper = mount(IndustryClassification, mountOptions)
    await flushPromises()

    expect(centerSlot.textContent).toContain('A股行业分类基础数据')
    const headerBtns = Array.from(rightSlot.querySelectorAll('button.action-btn'))
    expect(headerBtns.map(b => b.textContent?.trim())).toEqual([
      '上传 incon.dat',
      '从 Windows 拉取并同步',
      '同步行业分类',
    ])
    expect(headerBtns[2]?.classList.contains('action-btn--primary')).toBe(true)
    expect(wrapper.find('.dc-header').exists()).toBe(false)

    expect(wrapper.text()).toContain('检测到行业库（5203 只）与最新交易日 2026-11-24 在市 A 股（5224 只）不一致')
    expect(wrapper.text()).toContain('待补行业新股 42 只')
    expect(wrapper.text()).toContain('已退市/摘牌待清理 21 只')
    expect(wrapper.text()).toContain('行情与财务并集显示 5245 只')
    expect(wrapper.text()).toContain('Windows 自动拉取')
    expect(wrapper.text()).toContain('本地缓存 tdxhy.cfg')
    expect(wrapper.text()).toContain('5670 条')
    wrapper.unmount()
  })

  it('triggers pullWindowsIndustry from top header and polls status by request_id until complete', async () => {
    mocks.get
      .mockResolvedValueOnce({ data: alignedPayload() })
      .mockResolvedValueOnce({
        data: alignedPayload({
          total_all: 5226,
          synced_at: '2026-11-24 18:30:00',
          market_alignment: {
            available: true,
            latest_trade_date: '2026-11-24',
            industry_count: 5226,
            market_active_count: 5224,
            data_center_union_count: 5226,
            aligned: true,
            missing_new_count: 0,
            stale_delisted_count: 0,
            pending_ipo_count: 2,
          },
        }),
      })
    mocks.pullWindowsIndustry.mockResolvedValue({
      data: { status: 'success', data: { id: 'req-001', status: 'queued' } },
    })
    mocks.getSyncIndustryStatus
      .mockResolvedValueOnce({
        data: { status: 'success', data: { status: 'running', stage: 'pulling_windows' } },
      })
      .mockResolvedValueOnce({
        data: {
          status: 'success',
          data: { status: 'idle', stage: 'done', message: 'Windows 拉取与行业分类同步完成', last_run: '2026-11-24 18:30:00' },
        },
      })

    const wrapper = mount(IndustryClassification, mountOptions)
    await flushPromises()

    const pullBtn = Array.from(rightSlot.querySelectorAll('button')).find(
      b => b.textContent?.trim() === '从 Windows 拉取并同步',
    )
    expect(pullBtn).toBeTruthy()
    pullBtn!.click()
    await flushPromises()

    expect(mocks.pullWindowsIndustry).toHaveBeenCalledWith(true)

    await vi.advanceTimersByTimeAsync(2000)
    await flushPromises()
    expect(mocks.getSyncIndustryStatus).toHaveBeenCalledWith('req-001')

    await vi.advanceTimersByTimeAsync(2000)
    await flushPromises()

    expect(messages.success).toHaveBeenCalledWith('Windows 拉取与行业分类同步完成')
    expect(wrapper.text()).toContain('已与 2026-11-24 在市 A 股 5224 只完全对齐')
    expect(wrapper.text()).toContain('另含已预收录待上市新股 2 只')
    wrapper.unmount()
  })

  it('auto-polls sync status when incon.dat file input selects file and returns auto_sync_started=true', async () => {
    mocks.get.mockResolvedValue({ data: alignedPayload() })
    mocks.uploadIndustryMapping.mockResolvedValue({
      data: { status: 'success', message: '行业映射文件已上传，已自动启动全市场行业同步', has_rshy: true, auto_sync_started: true },
    })
    mocks.getSyncIndustryStatus.mockResolvedValueOnce({
      data: { status: 'success', data: { status: 'idle', last_run: '2026-11-24 18:35:00' } },
    })

    const wrapper = mount(IndustryClassification, mountOptions)
    await flushPromises()

    const inputEl = wrapper.find('input[type="file"][accept=".dat"]').element as HTMLInputElement
    const file = new File(['dummy'], 'incon.dat')
    Object.defineProperty(inputEl, 'files', { value: [file], configurable: true })
    inputEl.dispatchEvent(new Event('change'))
    await flushPromises()

    expect(mocks.uploadIndustryMapping).toHaveBeenCalledWith(file, true)
    await vi.advanceTimersByTimeAsync(2000)
    await flushPromises()

    expect(mocks.getSyncIndustryStatus).toHaveBeenCalledWith(undefined)
    expect(messages.success).toHaveBeenCalledWith('行业分类同步完成')
    wrapper.unmount()
  })
})
