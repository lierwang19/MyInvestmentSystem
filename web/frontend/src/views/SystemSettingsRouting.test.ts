import { describe, it, expect, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import { defineComponent, onMounted, ref } from 'vue'

const counts = vi.hoisted(() => ({
  systemSettingsMounts: 0,
  strategyMounts: 0,
  opsMounts: 0,
}))

vi.mock('../api', () => ({
  default: {
    get: vi.fn().mockResolvedValue({ data: { status: 'success', data: [] } }),
    post: vi.fn(),
    put: vi.fn(),
    delete: vi.fn(),
  },
  userMessage: (_e: any, fb: string) => fb,
}))

vi.mock('../composables/useIpoToday', () => ({
  useIpoToday: () => ({
    ipoTodayItems: ref([]),
    ipoTodayCount: ref(0),
    showIpoBanner: ref(false),
  }),
}))

vi.mock('../components/Sidebar.vue', () => ({
  default: { template: '<aside class="sidebar-stub" />' },
}))

vi.mock('../components/ErrorBoundary.vue', () => ({
  default: { template: '<div><slot /></div>' },
}))

vi.mock('../components/settings/StrategyParamsWorkspace.vue', () => ({
  default: defineComponent({
    name: 'StrategyParamsWorkspace',
    setup(_props, { expose }) {
      const draftNote = ref('initial-strategy')
      const saving = ref(false)
      const loading = ref(false)
      onMounted(() => {
        counts.strategyMounts++
      })
      expose({
        hasChanges: ref(true),
        changeCount: ref(1),
        saving,
        loading,
        save: vi.fn().mockResolvedValue(true),
        reset: vi.fn(),
      })
      return { draftNote }
    },
    template: '<div class="strategy-ws-mock"><input class="strategy-draft-input" v-model="draftNote" /></div>',
  }),
}))

vi.mock('../components/settings/OpsWorkspace.vue', () => ({
  default: defineComponent({
    name: 'OpsWorkspace',
    setup(_props, { expose }) {
      const draftSchedule = ref('09:30')
      const saving = ref(false)
      const loading = ref(false)
      onMounted(() => {
        counts.opsMounts++
      })
      expose({
        hasChanges: ref(false),
        changeCount: ref(0),
        saving,
        loading,
        save: vi.fn().mockResolvedValue(true),
        reset: vi.fn(),
      })
      return { draftSchedule }
    },
    template: '<div class="ops-ws-mock"><input class="ops-draft-input" v-model="draftSchedule" /></div>',
  }),
}))

import App from '../App.vue'
import SystemSettings from './SystemSettings.vue'
import { useAccountStore } from '../stores/account'

describe('App.vue + SystemSettings.vue real router draft preservation', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    counts.systemSettingsMounts = 0
    counts.strategyMounts = 0
    counts.opsMounts = 0
    setActivePinia(createPinia())
  })

  it('reuses SystemSettings instance and preserves unsaved drafts across tab clicks, back, and forward', async () => {
    const store = useAccountStore()
    store.accountsLoaded = true
    store.accounts = [{ id: 'acc-1', name: 'A-01' } as any]
    store.currentAccountId = 'acc-1'

    const WrappedSettings = defineComponent({
      name: 'SystemSettingsRouteWrapper',
      components: { SystemSettings },
      setup() {
        onMounted(() => {
          counts.systemSettingsMounts++
        })
      },
      template: '<SystemSettings />',
    })

    const router = createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/system-settings', name: '系统设置', component: WrappedSettings, meta: { settingsTab: 'strategy' } },
        { path: '/system-settings/strategy', name: '策略设置', component: WrappedSettings, meta: { settingsTab: 'strategy' } },
        { path: '/system-settings/ops', name: '运维设置', component: WrappedSettings, meta: { settingsTab: 'ops' } },
      ],
    })

    await router.push('/system-settings')
    await router.isReady()

    const wrapper = mount(App, {
      global: {
        plugins: [router],
        directives: { loading: () => {} },
        stubs: {
          'el-container': { template: '<div><slot /></div>' },
          'el-aside': { template: '<div><slot /></div>' },
          'el-header': { template: '<div><slot /></div>' },
          'el-main': { template: '<div><slot /></div>' },
          'el-drawer': { template: '<div />' },
          'el-button': { template: '<button><slot /></button>' },
          'el-icon': { template: '<i />' },
          'el-empty': { template: '<div />' },
        },
      },
    })
    await flushPromises()

    expect(counts.systemSettingsMounts).toBe(1)
    expect(counts.strategyMounts).toBe(1)
    expect(counts.opsMounts).toBe(0)

    // Edit unsaved draft in StrategyParamsWorkspace
    const stratInput = wrapper.find('input.strategy-draft-input')
    await stratInput.setValue('unsaved-strategy-edit')

    // Click "数据与运维" tab -> navigates to /system-settings/ops WITHOUT remounting SystemSettings
    const tabs = wrapper.findAll('button.ss-hat-tab')
    await tabs[1]!.trigger('click')
    await flushPromises()

    expect(router.currentRoute.value.path).toBe('/system-settings/ops')
    expect(tabs[1]!.classes()).toContain('active')
    expect(counts.systemSettingsMounts).toBe(1)
    expect(counts.strategyMounts).toBe(1)
    expect(counts.opsMounts).toBe(1)

    // Edit unsaved draft in OpsWorkspace
    const opsInput = wrapper.find('input.ops-draft-input')
    await opsInput.setValue('15:45')

    // Browser back -> /system-settings, active tab = strategy, unsaved strategy draft preserved
    router.back()
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/system-settings')
    expect(wrapper.findAll('button.ss-hat-tab')[0]!.classes()).toContain('active')
    expect((wrapper.find('input.strategy-draft-input').element as HTMLInputElement).value).toBe('unsaved-strategy-edit')
    expect(counts.systemSettingsMounts).toBe(1)
    expect(counts.strategyMounts).toBe(1)

    // Browser forward -> /system-settings/ops, active tab = ops, unsaved ops draft preserved
    router.forward()
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/system-settings/ops')
    expect(wrapper.findAll('button.ss-hat-tab')[1]!.classes()).toContain('active')
    expect((wrapper.find('input.ops-draft-input').element as HTMLInputElement).value).toBe('15:45')
    expect(counts.opsMounts).toBe(1)

    wrapper.unmount()
  })
})
