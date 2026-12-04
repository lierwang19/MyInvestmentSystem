import { describe, it, expect, vi, beforeEach } from 'vitest'
import { defineComponent } from 'vue'
import { mount, flushPromises } from '@vue/test-utils'
import IndustryValuation from './IndustryValuation.vue'
import { industryValuationService } from '../services/industryValuation'

const { mockConfirm, mockMsgSuccess, mockMsgError, mockMsgWarning, mockDispose, mockSetOption } = vi.hoisted(() => ({
  mockConfirm: vi.fn(),
  mockMsgSuccess: vi.fn(),
  mockMsgError: vi.fn(),
  mockMsgWarning: vi.fn(),
  mockDispose: vi.fn(),
  mockSetOption: vi.fn(),
}))

vi.mock('element-plus', async (importOriginal) => {
  const actual = await importOriginal<any>()
  return {
    ...actual,
    ElMessage: {
      success: mockMsgSuccess,
      error: mockMsgError,
      warning: mockMsgWarning,
    },
    ElMessageBox: {
      confirm: mockConfirm,
    },
  }
})

vi.mock('echarts', () => ({
  init: vi.fn(() => ({
    setOption: mockSetOption,
    dispose: mockDispose,
  })),
  graphic: {
    LinearGradient: vi.fn(),
  },
}))

vi.mock('../services/industryValuation', () => ({
  industryValuationService: {
    getSummary: vi.fn(),
    getHistory: vi.fn(),
    refresh: vi.fn(),
    applyAnchor: vi.fn(),
  },
}))

const mockItems = [
  {
    industry: '银行',
    parent_l1: '金融',
    stock_count: 42,
    pb_current: 0.62,
    pb_pct: 45.0,
    pb_p0: 0.45,
    pb_p10: 0.50,
    pb_p20: 0.55,
    pb_p50: 0.65,
    pb_p80: 0.85,
    pb_anchor: 0.50,
    pb_anchor_source: 'explicit',
    pe_current: 5.5,
    pe_pct: 30.0,
    pe_p0: 4.1,
    pe_p10: 4.5,
    pe_p20: 5.0,
    pe_p50: 6.0,
    pe_p80: 7.5,
    pe_anchor: 5.0,
    pe_anchor_source: 'explicit',
  },
  {
    industry: '半导体',
    parent_l1: '电子',
    stock_count: 156,
    pb_current: 3.80,
    pb_pct: 12.0,
    pb_p0: 2.10,
    pb_p10: 2.80,
    pb_p20: 3.20,
    pb_p50: 4.50,
    pb_p80: 6.20,
    pb_anchor: 1.50,
    pb_anchor_source: 'explicit',
    pe_current: 45.0,
    pe_pct: 70.0,
    pe_p0: 20.0,
    pe_p10: 28.0,
    pe_p20: 35.0,
    pe_p50: 42.0,
    pe_p80: 60.0,
    pe_anchor: 10.0,
    pe_anchor_source: 'default',
  },
  {
    industry: '煤炭',
    parent_l1: '能源',
    stock_count: 28,
    pb_current: 1.25,
    pb_pct: 82.0,
    pb_p0: 0.72,
    pb_p10: 0.85,
    pb_p20: 0.95,
    pb_p50: 1.15,
    pb_p80: 1.30,
    pb_anchor: 0.80,
    pb_anchor_source: 'explicit',
    pe_current: 9.2,
    pe_pct: 60.0,
    pe_p0: 5.0,
    pe_p10: 6.0,
    pe_p20: 7.0,
    pe_p50: 8.5,
    pe_p80: 11.0,
    pe_anchor: 8.0,
    pe_anchor_source: 'explicit',
  },
]

const ElAlertStub = defineComponent({
  name: 'ElAlertStub',
  props: ['title', 'type'],
  template: '<div class="el-alert-stub" :data-type="type">{{ title }}</div>',
})

const ElDialogStub = defineComponent({
  name: 'ElDialogStub',
  props: ['modelValue', 'title'],
  emits: ['update:modelValue'],
  template: '<div v-if="modelValue" class="el-dialog-stub" :data-title="title"><slot /></div>',
})

const mountPage = async () => {
  const wrapper = mount(IndustryValuation, {
    global: {
      stubs: {
        'el-select': true,
        'el-option': true,
        'el-input': true,
        'el-alert': ElAlertStub,
        'el-dialog': ElDialogStub,
      },
      directives: {
        loading: () => {},
      },
    },
  })
  await flushPromises()
  return wrapper
}

const getRenderedIndustries = (wrapper: ReturnType<typeof mount>) =>
  wrapper.findAll('tbody tr .iv-ind-name').map(n => n.text())

describe('IndustryValuation tri-state sorting', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    ;(industryValuationService.getSummary as any).mockResolvedValue({
      data: {
        status: 'success',
        data: {
          asof_date: '2026-11-25',
          items: mockItems,
        },
      },
    })
  })

  it('defaults to backend original order and cycles asc -> desc -> original on stock_count, industry, and anchor', async () => {
    const wrapper = await mountPage()

    // Initial order matches backend response
    expect(getRenderedIndustries(wrapper)).toEqual(['银行', '半导体', '煤炭'])

    const headers = wrapper.findAll('thead th')
    const industryTh = headers.find(th => th.text().includes('行业名称'))!
    const sampleTh = headers.find(th => th.text().includes('样本'))!
    const anchorTh = headers.find(th => th.text().includes('系统锚点'))!

    // 1. 样本: asc (28, 42, 156) -> desc (156, 42, 28) -> default (银行, 半导体, 煤炭)
    await sampleTh.trigger('click')
    expect(getRenderedIndustries(wrapper)).toEqual(['煤炭', '银行', '半导体'])
    expect(sampleTh.text()).toContain('↑')

    await sampleTh.trigger('click')
    expect(getRenderedIndustries(wrapper)).toEqual(['半导体', '银行', '煤炭'])
    expect(sampleTh.text()).toContain('↓')

    await sampleTh.trigger('click')
    expect(getRenderedIndustries(wrapper)).toEqual(['银行', '半导体', '煤炭'])
    expect(sampleTh.text()).not.toContain('↑')
    expect(sampleTh.text()).not.toContain('↓')

    // 2. 系统锚点: asc (0.50, 0.80, 1.50) -> desc -> default
    await anchorTh.trigger('click')
    expect(getRenderedIndustries(wrapper)).toEqual(['银行', '煤炭', '半导体'])
    expect(anchorTh.text()).toContain('↑')

    await anchorTh.trigger('click')
    expect(getRenderedIndustries(wrapper)).toEqual(['半导体', '煤炭', '银行'])
    expect(anchorTh.text()).toContain('↓')

    await anchorTh.trigger('click')
    expect(getRenderedIndustries(wrapper)).toEqual(['银行', '半导体', '煤炭'])

    // 3. 行业名称: asc (zh-CN) -> desc -> default
    await industryTh.trigger('click')
    expect(getRenderedIndustries(wrapper)).toEqual(['半导体', '煤炭', '银行'])
    expect(industryTh.text()).toContain('↑')

    await industryTh.trigger('click')
    expect(getRenderedIndustries(wrapper)).toEqual(['银行', '煤炭', '半导体'])
    expect(industryTh.text()).toContain('↓')

    await industryTh.trigger('click')
    expect(getRenderedIndustries(wrapper)).toEqual(['银行', '半导体', '煤炭'])
  })
})

describe('IndustryValuation Round 4 freshness, stale guard, error isolation & precision sync', () => {
  const mkHistoryResponse = (overrides: Record<string, any> = {}) => ({
    data: {
      status: 'success',
      data: {
        level: 'l2',
        industry: '银行',
        parent_l1: '金融',
        anchor_key: '银行',
        window_years: 5,
        asof_date: '2026-11-25',
        expected_asof_date: '2026-11-25',
        asof_stale: false,
        asof_missing: false,
        available_factors: ['pb', 'pe'],
        config_hash: 'hash-v1',
        summary: {
          stock_count: 42,
          sample_days: 1000,
          pb_current: 0.62,
          pb_p0: 0.45,
          pb_p10: 0.50,
          pb_p20: 0.55,
          pb_p50: 0.65,
          pb_p80: 0.85,
          pb_pct: 45.0,
          pb_anchor: 0.50,
          pe_current: 5.5,
          pe_p0: 4.1,
          pe_p10: 4.5,
          pe_p20: 5.0,
          pe_p50: 6.0,
          pe_p80: 7.5,
          pe_pct: 30.0,
          pe_anchor: 5.0,
        },
        series: [{ trade_date: '2026-11-25', pb: 0.62, pe: 5.5, pb_count: 42, pe_count: 42 }],
        ...overrides,
      },
    },
  })

  beforeEach(() => {
    vi.clearAllMocks()
    ;(industryValuationService.getSummary as any).mockResolvedValue({
      data: {
        status: 'success',
        data: {
          asof_date: '2026-11-25',
          expected_asof_date: '2026-11-25',
          asof_stale: false,
          asof_missing: false,
          available_factors: ['pb', 'pe'],
          config_hash: 'hash-v1',
          items: mockItems,
        },
      },
    })
  })

  it('shows summary warning banner when only one factor is present in available_factors', async () => {
    ;(industryValuationService.getSummary as any).mockResolvedValueOnce({
      data: {
        status: 'success',
        data: {
          asof_date: '2026-11-25',
          expected_asof_date: '2026-11-25',
          asof_stale: false,
          asof_missing: false,
          available_factors: ['pb'],
          items: mockItems,
        },
      },
    })
    const wrapperPbOnly = await mountPage()
    const alertPb = wrapperPbOnly.find('.el-alert-stub')
    expect(alertPb.exists()).toBe(true)
    expect(alertPb.attributes('data-type')).toBe('warning')
    expect(alertPb.text()).toContain('缺少 PE(TTM)')
    expect(alertPb.text()).not.toContain('缺少 PB')

    ;(industryValuationService.getSummary as any).mockResolvedValueOnce({
      data: {
        status: 'success',
        data: {
          asof_date: '2026-11-25',
          expected_asof_date: '2026-11-25',
          asof_stale: false,
          asof_missing: true,
          available_factors: ['pe'],
          items: mockItems,
        },
      },
    })
    const wrapperPeOnly = await mountPage()
    const alertPe = wrapperPeOnly.find('.el-alert-stub')
    expect(alertPe.exists()).toBe(true)
    expect(alertPe.attributes('data-type')).toBe('warning')
    expect(alertPe.text()).toContain('缺少 PB')
    expect(alertPe.text()).not.toContain('PE(TTM)')
  })

  it('normalizes decimal precision before confirm, submit, and writeback (P1-14)', async () => {
    ;(industryValuationService.getHistory as any).mockResolvedValueOnce(mkHistoryResponse())
    mockConfirm.mockResolvedValueOnce('confirm')
    ;(industryValuationService.applyAnchor as any).mockResolvedValueOnce({
      data: {
        status: 'success',
        data: {
          anchor_key: '银行',
          metric: 'pb',
          value: 1.23,
          config_hash: 'hash-v2',
        },
      },
    })

    const wrapper = await mountPage()
    await wrapper.find('tbody tr.iv-row').trigger('click')
    await flushPromises()

    const input = wrapper.find('input.iv-draft-input')
    expect(input.exists()).toBe(true)
    await input.setValue('1.234')

    const applyBtn = wrapper.find('.iv-apply-right .action-btn--primary')
    await applyBtn.trigger('click')
    await flushPromises()

    expect(mockConfirm).toHaveBeenCalledTimes(1)
    expect(mockConfirm.mock.calls[0][0]).toContain('更新为 1.23？')
    expect(industryValuationService.applyAnchor).toHaveBeenCalledWith('银行', 'pb', 1.23, 'hash-v1')
    expect((wrapper.find('input.iv-draft-input').element as HTMLInputElement).value).toBe('1.23')
    expect(wrapper.find('.el-dialog-stub .anchor-explicit').text()).toBe('1.23')
  })

  it('masks stale quantiles, hides apply bar when history is stale, and isolates failed switch from B to C', async () => {
    // 1. Stale history response blocks anchor modification & masks P0..P80
    ;(industryValuationService.getHistory as any).mockResolvedValueOnce(
      mkHistoryResponse({
        asof_stale: true,
        stale_reason: 'cutoff_mismatch',
        expected_asof_date: '2026-11-26',
      }),
    )

    const wrapper = await mountPage()
    const rows = wrapper.findAll('tbody tr.iv-row')
    await rows[0].trigger('click')
    await flushPromises()

    expect(wrapper.find('input.iv-draft-input').exists()).toBe(false)
    expect(wrapper.find('.iv-apply-bar--disabled').exists()).toBe(true)
    expect(wrapper.find('.iv-summary-strip .val-p0').text()).toBe('—')
    expect(wrapper.find('.el-dialog-stub .el-alert-stub').attributes('data-type')).toBe('warning')

    // 2. Open fresh history for B ('银行'), then switch to C ('半导体') which rejects -> B data/chart cleared
    ;(industryValuationService.getHistory as any).mockResolvedValueOnce(mkHistoryResponse())
    await rows[0].trigger('click')
    await flushPromises()
    expect(wrapper.find('.el-dialog-stub').attributes('data-title')).toContain('银行')
    expect(wrapper.find('input.iv-draft-input').exists()).toBe(true)

    ;(industryValuationService.getHistory as any).mockRejectedValueOnce(new Error('network down'))
    await rows[1].trigger('click')
    await flushPromises()

    expect(mockDispose).toHaveBeenCalled()
    expect(wrapper.find('.el-dialog-stub').attributes('data-title')).toContain('半导体')
    expect(wrapper.find('.iv-summary-strip').exists()).toBe(false)
    expect(wrapper.find('input.iv-draft-input').exists()).toBe(false)
    const errAlert = wrapper.find('.el-dialog-stub .el-alert-stub')
    expect(errAlert.exists()).toBe(true)
    expect(errAlert.attributes('data-type')).toBe('error')
    expect(errAlert.text()).toContain('半导体')
  })
})
