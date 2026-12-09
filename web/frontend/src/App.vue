<template>
  <div class="app-container">
    <el-container class="layout-container">
      <el-aside width="220px" class="layout-sidebar">
         <Sidebar />
      </el-aside>
      <el-drawer v-model="menuOpen" direction="ltr" size="min(280px, 85vw)" :with-header="false" class="mobile-navigation" aria-label="主导航">
        <Sidebar />
      </el-drawer>
      <el-container class="layout-content">
        <el-header class="layout-header">
           <el-button class="mobile-menu-button" circle aria-label="打开导航菜单" @click="menuOpen = true">
             <el-icon><Menu /></el-icon>
           </el-button>
           <div class="breadcrumb">
               <span class="breadcrumb-app">InvestPro</span>
               <span class="breadcrumb-sep">/</span>
               <span class="breadcrumb-page">{{ currentRouteName }}</span>
           </div>
           <!-- 账户标签（按账户联动页面） -->
           <div class="header-account-tabs" v-if="showAccountTabs && headerAccounts.length > 0">
               <button
               v-for="acc in headerAccounts"
               :key="acc.id"
               type="button"
               :class="['hat-tab', { active: activeAccountTab === acc.id }]"
               @click="switchHeaderAccount(acc.id)"
             >{{ acc.name }}</button>
           </div>
           <!-- 顶栏中间挂载槽（如行情与财务页的视图标签，左对齐） -->
           <div v-else id="header-center-slot" class="header-center-slot"></div>
           <!-- 顶栏右上角挂载槽：持仓分析页通过 Teleport 注入「总市值 / 总资产 / 仓位」 -->
           <div id="header-right-slot" class="header-right-slot"></div>
        </el-header>
        <div v-if="showIpoBanner" class="top-notice" @click="goToIpoNotice">
          <div class="top-notice-main">
            <span class="top-notice-dot"></span>
            <span class="top-notice-text">今日有 {{ ipoBadgeText }} 只新股可申购</span>
            <span v-if="ipoTodayNames" class="top-notice-names">{{ ipoTodayNames }}</span>
          </div>
          <el-button size="small" text class="top-notice-link">查看打新日历</el-button>
        </div>
        <el-main class="layout-main">
          <ErrorBoundary>
            <router-view v-slot="{ Component, route: viewRoute }">
              <!-- 高频核心页缓存实例，切回时免重新拉数/重建表格；不再包 Transition：
                   out-in 过渡遇多根节点（Fragment）组件会死锁导致整页白屏，去掉后切页零延迟瞬开 -->
              <keep-alive v-if="canShowContent" :include="keepAliveInclude">
                <component :is="Component" :key="getRouteViewKey(viewRoute)" />
              </keep-alive>
              <!-- 账户列表首次加载未完成时先显示加载占位，避免刷新首帧误闪「请先创建账户」 -->
              <div v-else-if="!store.accountsLoaded" v-loading="true" style="min-height: 240px;"></div>
              <div v-else class="no-account-state">
                  <el-empty description="请先在账户管理中创建账户" />
              </div>
            </router-view>
          </ErrorBoundary>
        </el-main>
      </el-container>
    </el-container>
  </div>
</template>

<script setup lang="ts">
import Sidebar from './components/Sidebar.vue'
import ErrorBoundary from './components/ErrorBoundary.vue'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Menu } from '@element-plus/icons-vue'
import { useAccountStore } from './stores/account'
import { storeToRefs } from 'pinia'
import { useIpoToday } from './composables/useIpoToday'

const route = useRoute()
const menuOpen = ref(false)
watch(() => route.path, () => { menuOpen.value = false })
const router = useRouter()
const store = useAccountStore()
const { currentAccountId, headerAccounts } = storeToRefs(store)

// 顶栏账户标签依赖此初始化；已加载过则跳过，避免页面停在加载占位。
onMounted(() => {
    if (!store.accountsLoaded) store.fetchAccounts()
})

const currentRouteName = computed(() => route.name || 'Dashboard')
// SystemSettings 多标签路由复用同一组件实例，切 tab 保留未保存草稿
const getRouteViewKey = (r: { path: string; meta?: Record<string, any> }) =>
  typeof r?.meta?.settingsTab === 'string' ? 'system-settings' : r.path

// keep-alive 白名单：按组件名匹配（各视图用 defineOptions({ name }) 显式声明，均带 isRouteActive 懒刷新防后台并发）
const keepAliveInclude = [
  'MarketOverview',
  'HoldingsAnalysis',
  'Watchlist',
  'StockPool',
  'RpsScreener',
  'AccountOverview',
  'ArchivedHoldings',
  'TTrading',
  'CapitalFlows',
  'IndustryValuation',
  'StrategySignals',
  'Portfolio',
  'BacktestCenter',
  'StrategyConfig',
]

const systemRoutes = [
  '/brokers',
  '/accounts-manage',
  '/industry',
  '/import-flow',
  '/upload',
  '/strategy/config',
  '/strategy/signals',
  '/backtest',
  '/data-center/industry',
  '/data-center/industry-valuation',
  '/data-center/import-flow',
  '/data-center/market-etl',
  '/data-center/ipo-notice',
  '/system-settings',
  '/system-settings/strategy',
  '/system-settings/ops',
  // 不依赖账户上下文的全局页面：无账户或首帧账户未加载完时也必须渲染
  '/stock-pool',
  '/rps-screener',
  '/watchlist',
  '/account-overview',
  '/portfolio',
]
// NotFound（404）页同样不能被「请先创建账户」拦截
const isSystemRoute = computed(() => systemRoutes.includes(route.path) || route.name === 'NotFound')
const canShowContent = computed(() => store.currentAccountId || isSystemRoute.value)

// 账户标签在所有按账户维度/支持账户联动的路由显示
const accountTabRoutes = [
  '/market-overview',
  '/holdings',
  '/watchlist',
  '/stock-pool',
  '/rps-screener',
  '/t-trading',
  '/portfolio',
  '/strategy/signals',
  '/archived',
  '/capital-flows',
  '/data-center/import-flow',
]
const showAccountTabs = computed(() => accountTabRoutes.includes(route.path))

const activeAccountTab = ref<string>('')
watch(currentAccountId, (id) => {
  if (id && id !== activeAccountTab.value) activeAccountTab.value = id
}, { immediate: true })

const { ipoTodayItems, ipoTodayCount, showIpoBanner } = useIpoToday()
const ipoBadgeText = computed(() => (ipoTodayCount.value > 99 ? '99+' : String(ipoTodayCount.value)))
const ipoTodayNames = computed(() => {
  const names = ipoTodayItems.value.slice(0, 3).map((item: any) => item?.name).filter(Boolean)
  if (names.length === 0) return ''
  const suffix = ipoTodayCount.value > names.length ? ' 等' : ''
  return `${names.join('、')}${suffix}`
})

function switchHeaderAccount(id: string) {
  if (id !== currentAccountId.value) store.switchAccount(id)
  activeAccountTab.value = id
}

function goToIpoNotice() {
  router.push('/data-center/market-etl')
}
</script>

<style scoped>
.app-container {
    height: 100vh;
    background: transparent;
}

.layout-container {
    height: 100%;
}

.layout-content { min-width: 0; }
.mobile-menu-button { display: none; }

.layout-sidebar {
    background: var(--sidebar-bg);
    backdrop-filter: blur(24px) saturate(180%);
    -webkit-backdrop-filter: blur(24px) saturate(180%);
    border-right: 1px solid var(--border-color);
    position: relative;
    z-index: 20;
    box-shadow: 4px 0 24px rgba(0, 0, 0, 0.2);
}

.layout-header {
    background: var(--header-bg);
    backdrop-filter: blur(14px) saturate(160%);
    -webkit-backdrop-filter: blur(14px) saturate(160%);
    border-bottom: 1px solid var(--border-color);
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    align-items: center;
    gap: 16px;
    height: auto !important;
    min-height: 56px;
    color: var(--text-color);
    z-index: 10;
    padding: 8px 24px;
    box-shadow: 0 1px 0 rgba(59, 130, 246, 0.03);
    position: relative;
}

.layout-main {
    --layout-main-pad-top: 24px;
    background-color: transparent;
    padding: var(--layout-main-pad-top) 28px;
    overflow-y: auto;
}

.top-notice {
    min-height: 42px;
    padding: 0 24px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    border-bottom: 1px solid rgba(245, 158, 11, 0.18);
    background: linear-gradient(90deg, rgba(245, 158, 11, 0.12), rgba(249, 115, 22, 0.08));
    cursor: pointer;
}

.top-notice-main {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
}

.top-notice-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    flex-shrink: 0;
    background: #f59e0b;
    box-shadow: 0 0 0 6px rgba(245, 158, 11, 0.12);
}

.top-notice-text {
    font-size: 13px;
    font-weight: 700;
    color: var(--text-color);
    white-space: nowrap;
}

.top-notice-names {
    font-size: 12px;
    color: var(--text-secondary);
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}

.top-notice-link {
    flex-shrink: 0;
}

.no-account-state {
    display: flex;
    justify-content: center;
    align-items: center;
    height: 100%;
}

/* ── Breadcrumb ── */
.breadcrumb {
    grid-column: 1;
    justify-self: start;
    display: flex;
    align-items: center;
    gap: 0;
    font-size: 13px;
    flex-shrink: 0;
    min-width: 0;
}

.breadcrumb-app {
    color: var(--text-muted);
    font-weight: 500;
}

.breadcrumb-sep {
    color: var(--text-muted);
    margin: 0 8px;
    opacity: 0.5;
}

.breadcrumb-page {
    color: var(--text-secondary);
    font-weight: 500;
}

/* ── Header Account Tabs — Apple / Linear 风格圆角胶囊分段器 ── */
.header-account-tabs {
    grid-column: 2;
    justify-self: center;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: center;
    gap: 3px;
    width: fit-content;
    height: auto;
    padding: 3px;
    border-radius: 10px;
    background: rgba(255, 255, 255, 0.06);
    border: 1px solid var(--border-color);
    min-width: 0;
    max-width: 100%;
}

.hat-tab {
    position: relative;
    height: 28px;
    display: flex;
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

.hat-tab:hover { color: var(--text-secondary); }

/* 暗色：悬浮白玻璃胶囊 */
.hat-tab.active {
    background: rgba(255, 255, 255, 0.12);
    color: #f8fafc;
    font-weight: 600;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
}

/* 亮色：凹槽底 + 纯白浮起胶囊 */
[data-theme="light"] .header-account-tabs {
    background: rgba(15, 23, 42, 0.045);
}
[data-theme="light"] .hat-tab.active {
    background: #ffffff;
    color: #0f172a;
    font-weight: 600;
    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.10);
}

/* ── Header Center Slot（页面自定义顶栏标签，左对齐） ── */
.header-center-slot {
    grid-column: 2;
    justify-self: start;
    display: flex;
    align-items: center;
    min-width: 0;
    max-width: 100%;
}

.header-center-slot:empty {
    display: none;
}

/* ── Header Right Slot（Teleport 挂载槽：持仓分析页注入总市值/总资产/仓位） ── */
.header-right-slot {
    grid-column: 3;
    justify-self: end;
    display: flex;
    align-items: center;
    flex-shrink: 0;
    gap: 0;
}

[data-theme="light"] .top-notice {
    border-bottom-color: rgba(217, 119, 6, 0.2);
    background: linear-gradient(90deg, rgba(254, 243, 199, 0.92), rgba(255, 237, 213, 0.85));
}

/* ── Page Transition ── */
.page-fade-enter-active {
    transition: opacity 0.25s ease, transform 0.25s ease;
}
.page-fade-leave-active {
    transition: opacity 0.15s ease;
}
.page-fade-enter-from {
    opacity: 0;
    transform: translateY(8px);
}
.page-fade-leave-to {
    opacity: 0;
}

@media (max-width: 900px) {
    .layout-sidebar { display: none; }
    .mobile-menu-button { display: inline-flex; flex-shrink: 0; }
    .layout-header { display: flex; justify-content: space-between; padding: 8px 16px; gap: 10px; flex-wrap: wrap; height: auto !important; min-height: 56px; }
    .breadcrumb { flex: 1; min-width: 0; }
    .breadcrumb-page { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .header-right-slot { order: 4; width: 100%; justify-content: space-between; padding: 6px 0 4px; border-top: 1px solid var(--border-color); }
    .header-right-slot:empty { display: none; }
    .header-account-tabs { position: static; transform: none; order: 3; width: 100%; max-width: 100%; height: auto; flex-wrap: wrap; justify-content: flex-start; }
    .header-center-slot { order: 3; width: 100%; justify-content: flex-start; }
    .hat-tab { padding: 0 14px; flex-shrink: 0; }
    .layout-main { --layout-main-pad-top: 18px; padding: var(--layout-main-pad-top) 16px; min-width: 0; }
    .top-notice { padding: 8px 16px; gap: 8px; }
    .top-notice-names { display: none; }
}

@media (max-width: 480px) {
    .breadcrumb-app, .breadcrumb-sep { display: none; }
    .layout-main { --layout-main-pad-top: 14px; padding: var(--layout-main-pad-top) 12px; }
}
</style>

<style>
.mobile-navigation .el-drawer__body { padding: 0; background: var(--sidebar-bg); }
@media (max-width: 900px) {
  .el-dialog { width: min(94vw, var(--el-dialog-width, 94vw)) !important; }
}
</style>
