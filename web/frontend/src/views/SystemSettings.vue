<template>
  <div class="ss-page">
    <!-- ── 顶栏中间插槽：与行情与财务页同款的圆角胶囊分段器 ── -->
    <Teleport to="#header-center-slot" v-if="headerCenterReady">
      <div class="ss-header-tabs" role="tablist" aria-label="系统设置分区">
        <button
          v-for="tab in tabs"
          :key="tab.key"
          type="button"
          role="tab"
          :aria-selected="activeTab === tab.key"
          :class="['ss-hat-tab', { active: activeTab === tab.key }]"
          @click="selectTab(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>
    </Teleport>

    <!-- ── 顶栏右上角插槽：当前分区主保存操作 ── -->
    <Teleport to="#header-right-slot" v-if="headerRightReady">
      <div class="action-bar">
        <button
          v-if="showResetButton"
          type="button"
          class="action-btn"
          :disabled="isSaving || isLoading"
          @click="resetCurrentTab"
        >
          重置更改
        </button>
        <button
          type="button"
          class="action-btn action-btn--primary"
          :disabled="isSaving || isLoading"
          @click="saveCurrentTab"
        >
          {{ isSaving ? '保存中…' : saveButtonLabel }}
        </button>
      </div>
    </Teleport>

    <!-- 兜底：脱离 App.vue 单独挂载时展示内联分段器与保存按钮 -->
    <div v-if="!headerCenterReady" class="ss-fallback-bar">
      <div class="ss-header-tabs" role="tablist" aria-label="系统设置分区">
        <button
          v-for="tab in tabs"
          :key="tab.key"
          type="button"
          role="tab"
          :aria-selected="activeTab === tab.key"
          :class="['ss-hat-tab', { active: activeTab === tab.key }]"
          @click="selectTab(tab.key)"
        >
          {{ tab.label }}
        </button>
      </div>
      <div class="action-bar">
        <button
          v-if="showResetButton"
          type="button"
          class="action-btn"
          :disabled="isSaving || isLoading"
          @click="resetCurrentTab"
        >
          重置更改
        </button>
        <button
          type="button"
          class="action-btn action-btn--primary"
          :disabled="isSaving || isLoading"
          @click="saveCurrentTab"
        >
          {{ isSaving ? '保存中…' : saveButtonLabel }}
        </button>
      </div>
    </div>

    <!-- ── Tab 1: 策略参数（全可视化工作区，无 YAML 文本编辑） ── -->
    <div v-show="activeTab === 'strategy'" class="ss-panel">
      <StrategyParamsWorkspace ref="strategyWorkspace" />
    </div>

    <!-- ── Tab 2: 数据与运维（统一工作区，按需挂载） ── -->
    <div v-if="opsMounted" v-show="activeTab === 'ops'" class="ss-panel">
      <OpsWorkspace ref="opsWorkspace" />
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, watch, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { notifyHoldingsChanged, notifyStrategyChanged } from '../services/holdings'
import StrategyParamsWorkspace from '../components/settings/StrategyParamsWorkspace.vue'
import OpsWorkspace from '../components/settings/OpsWorkspace.vue'

type SettingsTab = 'strategy' | 'ops'

const tabs: Array<{ key: SettingsTab; label: string }> = [
  { key: 'strategy', label: '策略参数' },
  { key: 'ops', label: '数据与运维' },
]

const route = useRoute()
const router = useRouter() as { push?: (to: any) => any; replace?: (to: any) => any }

const resolveTabFromRoute = (): SettingsTab => {
  const metaTab = route.meta?.settingsTab as string | undefined
  if (metaTab === 'ops' || metaTab === 'strategy') {
    return metaTab
  }
  if (route.path.endsWith('/ops')) return 'ops'
  return 'strategy'
}

const tabToPath = (tab: SettingsTab): string =>
  tab === 'ops' ? '/system-settings/ops' : '/system-settings'

const activeTab = ref<SettingsTab>(resolveTabFromRoute())
const opsMounted = ref(activeTab.value === 'ops')
const headerCenterReady = ref(false)
const headerRightReady = ref(false)
const strategyWorkspace = ref<InstanceType<typeof StrategyParamsWorkspace> | null>(null)
const opsWorkspace = ref<InstanceType<typeof OpsWorkspace> | null>(null)

const selectTab = (tab: SettingsTab) => {
  activeTab.value = tab
  const targetPath = tabToPath(tab)
  if (route.path !== targetPath) {
    if (typeof router?.push === 'function') {
      void router.push(targetPath)
    } else if (typeof router?.replace === 'function') {
      void router.replace(targetPath)
    }
  }
}

watch(
  () => [route.path, route.meta?.settingsTab],
  () => {
    activeTab.value = resolveTabFromRoute()
  },
)

watch(activeTab, (tab) => {
  if (tab === 'ops') opsMounted.value = true
})

const strategyHasChanges = computed(() => Boolean(strategyWorkspace.value?.hasChanges))
const strategyChangeCount = computed(() => Number(strategyWorkspace.value?.changeCount ?? 0))
const opsHasChanges = computed(() => Boolean(opsWorkspace.value?.hasChanges))
const opsChangeCount = computed(() => Number(opsWorkspace.value?.changeCount ?? 0))

const showResetButton = computed(() =>
  (activeTab.value === 'strategy' && strategyHasChanges.value) ||
  (activeTab.value === 'ops' && opsHasChanges.value),
)

const isSaving = computed(() =>
  activeTab.value === 'strategy'
    ? Boolean(strategyWorkspace.value?.saving)
    : Boolean(opsWorkspace.value?.saving),
)

const isLoading = computed(() =>
  activeTab.value === 'strategy'
    ? Boolean(strategyWorkspace.value?.loading)
    : Boolean(opsWorkspace.value?.loading),
)

const saveButtonLabel = computed(() => {
  if (activeTab.value === 'strategy') {
    return strategyChangeCount.value > 0
      ? `保存策略参数 (${strategyChangeCount.value})`
      : '保存策略参数'
  }
  return opsChangeCount.value > 0
    ? `保存运维配置 (${opsChangeCount.value})`
    : '保存运维配置'
})

const resetCurrentTab = async () => {
  if (activeTab.value === 'strategy') {
    await strategyWorkspace.value?.reset()
  } else {
    opsWorkspace.value?.reset()
  }
}

const saveCurrentTab = async () => {
  if (activeTab.value === 'strategy') {
    const ok = await strategyWorkspace.value?.save()
    if (ok === true) {
      notifyStrategyChanged()
      notifyHoldingsChanged()
    }
    return
  }
  await opsWorkspace.value?.save()
}

onMounted(() => {
  headerCenterReady.value = !!document.getElementById('header-center-slot')
  headerRightReady.value = !!document.getElementById('header-right-slot')
})
</script>

<style scoped>
.ss-page {
  padding: 0;
  width: 100%;
  display: flex;
  flex-direction: column;
  gap: 14px;
}

/* ── Header Tabs（与 App.vue .header-account-tabs / UploadCenter.vue .uc-header-tabs 完全一致） ── */
.ss-header-tabs {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 3px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-color);
}
.ss-hat-tab {
  position: relative;
  height: 28px;
  display: inline-flex;
  align-items: center;
  padding: 0 12px;
  border-radius: 7px;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--text-muted);
  cursor: pointer;
  transition: background 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
  white-space: nowrap;
  user-select: none;
  border: 0;
  background: transparent;
  font-family: inherit;
}
.ss-hat-tab:hover {
  color: var(--text-secondary);
}
.ss-hat-tab.active {
  background: rgba(255, 255, 255, 0.12);
  color: #f8fafc;
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
}
[data-theme="light"] .ss-header-tabs {
  background: rgba(15, 23, 42, 0.045);
}
[data-theme="light"] .ss-hat-tab.active {
  background: #ffffff;
  color: #0f172a;
  font-weight: 600;
  box-shadow: 0 1px 3px rgba(15, 23, 42, 0.10);
}

/* ── Action Bar ── */
.ss-fallback-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 10px;
}
.action-bar {
  display: flex;
  align-items: center;
  gap: 8px;
}
.action-btn {
  padding: 5px 12px;
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid rgba(255, 255, 255, 0.10);
  color: var(--text-color);
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.4;
  cursor: pointer;
  font-family: inherit;
  transition: all 0.15s ease;
  white-space: nowrap;
}
.action-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.action-btn--primary {
  background: var(--primary-color);
  border-color: transparent;
  color: #fff;
  font-weight: 600;
}
.action-btn--primary:hover:not(:disabled) {
  background: var(--primary-hover, var(--primary-color));
  box-shadow: 0 3px 10px var(--primary-glow, rgba(37, 99, 235, 0.3));
  transform: translateY(-1px);
}
[data-theme="light"] .action-btn--primary {
  background: var(--primary-color);
  border-color: transparent;
  color: #fff;
}

.ss-panel {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.ss-desc {
  margin: 0;
  font-size: 12px;
  color: var(--text-muted);
}

.ops-warning {
  margin: 0;
}
</style>

<style>
@import '../components/settings/settings-shared.css';
</style>
