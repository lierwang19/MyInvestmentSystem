import { describe, it, expect, vi, afterEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import DataMaintenance from './DataMaintenance.vue'

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }))
vi.mock('../api', () => ({ default: mocks }))
vi.mock('element-plus', () => ({ ElMessage: { success: vi.fn(), warning: vi.fn() } }))

const defaultDiagnosis = {
  as_of: '2026-10-28',
  financial_as_of: '2026-10-28',
  total: 5245,
  repairable: true,
  recalculable: false,
  risk_missing: true,
  summary: { pb_verified: 5160, pb_computed: 5218, pe_verified: 3560, pe_computed: 3560 },
  items: [
    { key: 'price', category: 'action_required', label: '行情确实缺失', count: 2, samples: ['600000.SH'], reason: '需补齐' },
    { key: 'financial_stale', category: 'attention', label: '个股当期财报未披露', count: 1, samples: ['688613.SH'], reason: '无需补采' },
    { key: 'pe_nonpositive', category: 'normal_info', label: '亏损或零利润（负 PE 不参与评分）', count: 100, samples: ['000002.SZ'], reason: '正常规则' },
  ],
}

const options = {
  global: {
    stubs: {
      'el-button': { props: ['disabled'], template: '<button :disabled="disabled"><slot/></button>' },
      'el-alert': { props: ['title'], template: '<div>{{title}}</div>' },
      'el-select': { template: '<div><slot/></div>' },
      'el-option': true,
      'el-date-picker': true,
      'el-tag': { template: '<span><slot/></span>' },
      'el-table': { props: ['data'], template: '<div class="stub-table"><div v-for="(r,idx) in (data||[])" :key="idx">{{r.label || r.name}}</div></div>' },
      'el-table-column': true,
      'el-dialog': { props: ['modelValue'], template: '<section v-if="modelValue"><slot/><slot name="footer"/></section>' },
    },
  },
}

function setup(diag: any = defaultDiagnosis) {
  mocks.get.mockImplementation((url: string) => {
    if (url.endsWith('diagnostics')) return Promise.resolve({ data: { data: diag } })
    return Promise.resolve({ data: { data: { jobs: [], ready: true, expected_date: '2026-10-28', valuation_auto: { status: 'ok' }, market_pb_auto: { status: 'ok' }, financial_manifest: { status: 'ok' }, financial: { fresh: true, as_of: '2026-10-28' }, valuation: { fresh: true, latest_date: '2026-10-28', market_pb_date: '2026-10-28', pb_count: 5218 } } } })
  })
}

afterEach(() => vi.resetAllMocks())

describe('maintenance task separation', () => {
  it('does not claim readiness while valuation verification is pending', async () => {
    setup({ ...defaultDiagnosis, repairable: false, risk_missing: false, items: [
      { key: 'verification_pending', category: 'attention', label: '估值待独立口径校验', count: 2, samples: [] },
    ] })
    const wrapper = mount(DataMaintenance, options)
    await flushPromises()
    expect(wrapper.text()).not.toContain('核心数据与估值已就绪')
    expect(wrapper.text()).toContain('仍有 2 只估值待校验')
    wrapper.unmount()
  })
  it('starts a new diagnosis when scope changes during an existing request', async () => {
    let resolveOld!: (value: any) => void
    mocks.get.mockImplementation((url: string, config: any) => {
      if (!url.endsWith('diagnostics')) return Promise.resolve({ data: { data: { jobs: [] } } })
      if (config.params.scope === 'universe') return new Promise(resolve => { resolveOld = resolve })
      return Promise.resolve({ data: { data: { ...defaultDiagnosis, total: 2 } } })
    })
    const wrapper = mount(DataMaintenance, options)
    await flushPromises()
    const vm = wrapper.vm as any
    vm.scope = 'focus'
    vm.onScopeChange()
    await flushPromises()
    expect(mocks.get).toHaveBeenCalledWith('/api/system/data-center/diagnostics', { params: { scope: 'focus' } })
    resolveOld({ data: { data: defaultDiagnosis } })
    await flushPromises()
    expect(vm.diagnosis.total).toBe(2)
    wrapper.unmount()
  })
  it('defaults to universe scope, removes pipeline card, date recalculation, and legacy drip queue', async () => {
    setup()
    const wrapper = mount(DataMaintenance, options)
    await flushPromises()
    expect(mocks.get).toHaveBeenCalledWith('/api/system/data-center/diagnostics', { params: { scope: 'universe' } })
    expect(wrapper.text()).toContain('检查数据缺口')
    expect(wrapper.text()).toContain('补齐缺失数据')
    expect(wrapper.text()).toContain('重新计算')
    expect(wrapper.text()).toContain('风险数据缺失')
    expect(wrapper.text()).not.toContain('自动运行链路与数据备份')
    expect(wrapper.text()).not.toContain('enriched重算')
    expect(wrapper.text()).not.toContain('预览指定日期重算')
    expect(wrapper.text()).not.toContain('旧版滴灌补数队列')
    expect(wrapper.text()).not.toContain('补数队列')
    expect(wrapper.text()).not.toContain('重置轮次')
    expect(wrapper.get('details').text()).toContain('预览指定来源重抓')
    expect(wrapper.get('details').text()).toContain('校验估值口径')
    expect(wrapper.get('details').text()).toContain('创建完整数据库备份')
    wrapper.unmount()
  })

  it('shows healthy verdict and disables repair when repairable is false and separates normal info', async () => {
    setup({
      ...defaultDiagnosis,
      repairable: false,
      risk_missing: false,
      items: [
        { key: 'financial_stale', category: 'attention', label: '个股当期财报未披露', count: 1, samples: ['688613.SH'], reason: '无需补采' },
        { key: 'pe_nonpositive', category: 'normal_info', label: '亏损或零利润（负 PE 不参与评分）', count: 1658, samples: ['000002.SZ'], reason: '正常规则' },
      ],
    })
    const wrapper = mount(DataMaintenance, options)
    await flushPromises()
    expect(wrapper.text()).toContain('当前无需维护')
    expect(wrapper.text()).toContain('5245 只')
    expect(wrapper.text()).toContain('1658 只')
    expect(wrapper.text()).not.toContain('5,245')
    expect(wrapper.text()).not.toContain('1,658')
    expect(wrapper.text()).toContain('个股客观例外')
    expect(wrapper.text()).toContain('正常业务规则单列（无需维护）')
    const repairBtn = wrapper.findAll('button').find(b => b.text() === '补齐缺失数据')!
    expect(repairBtn.attributes('disabled')).toBeDefined()
    expect(wrapper.findAll('.stub-table').some(t => t.text().includes('亏损或零利润'))).toBe(false)
    await wrapper.findAll('button').find(b => b.text().startsWith('展开明细'))!.trigger('click')
    expect(wrapper.findAll('.stub-table').some(t => t.text().includes('亏损或零利润'))).toBe(true)
    wrapper.unmount()
  })

  it('previews a task before enqueueing and blocks execution when inputs are absent', async () => {
    setup()
    mocks.post.mockResolvedValue({
      data: {
        data: {
          kind: 'repair',
          label: '补齐缺失数据',
          total: 5245,
          options: { scope: 'universe', source: 'auto', start: '2026-10-28', end: '2026-10-28' },
          blocked: '缺少输入',
        },
      },
    })
    const wrapper = mount(DataMaintenance, options)
    await flushPromises()
    await wrapper.findAll('button').find(b => b.text() === '补齐缺失数据')!.trigger('click')
    await flushPromises()
    expect(mocks.post).toHaveBeenCalledWith('/api/system/data-center/preview', expect.objectContaining({ kind: 'repair' }))
    expect(mocks.post).not.toHaveBeenCalledWith('/api/system/data-center/jobs', expect.anything())
    expect(wrapper.findAll('button').find(b => b.text() === '执行任务')!.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('opens job detail dialog when clicking 查看 on a job record', async () => {
    const sampleJob = { id: 'job-1', kind: 'backup', status: 'done', requested_at: '2026-11-24T16:30:00+08:00', message: '备份成功完成' }
    mocks.get.mockImplementation((url: string) => {
      if (url.endsWith('diagnostics')) return Promise.resolve({ data: { data: { ...defaultDiagnosis, repairable: false, items: [] } } })
      return Promise.resolve({ data: { data: { jobs: [sampleJob], ready: true, expected_date: '2026-10-28' } } })
    })
    const wrapper = mount(DataMaintenance, {
      global: {
        stubs: {
          ...options.global.stubs,
          'el-table': { props: ['data'], template: '<div class="stub-table"><slot v-if="data?.length" /></div>' },
          'el-table-column': {
            template: '<div><slot :row="job" /></div>',
            data: () => ({ job: sampleJob }),
          },
        },
      },
    })
    await flushPromises()
    const viewBtn = wrapper.findAll('button').find(b => b.text() === '查看')!
    expect(viewBtn).toBeDefined()
    await viewBtn.trigger('click')
    expect(wrapper.text()).toContain('备份成功完成')
    wrapper.unmount()
  })
})
