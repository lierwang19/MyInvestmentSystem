<template>
  <div class="sidebar">
    <!-- Brand Area -->
    <div class="brand-area">
      <div class="brand-icon">
        <svg viewBox="0 0 24 24" width="28" height="28" fill="none">
          <path d="M3 3h8v8H3V3zm10 0h8v8h-8V3zM3 13h8v8H3v-8zm13 0l4 8h-8l4-8z" 
                fill="url(#brandGrad)" stroke="rgba(255,255,255,0.2)" stroke-width="0.5"/>
          <defs>
            <linearGradient id="brandGrad" x1="0" y1="0" x2="24" y2="24">
              <stop offset="0%" stop-color="#86868b"/>
              <stop offset="100%" stop-color="#48484a"/>
            </linearGradient>
          </defs>
        </svg>
      </div>
      <div class="brand-text">
        <span class="brand-name">InvestPro</span>
        <span class="brand-sub">智能投资系统</span>
      </div>
    </div>

    <el-menu
      :default-active="activePath"
      class="el-menu-vertical-demo custom-menu"
      router
      background-color="transparent"
      text-color="var(--text-secondary)"
      active-text-color="var(--primary-color)"
    >
      <!-- ── 决策主线 ── -->
      <div class="menu-group-title"><span class="group-dot" style="background:#0a84ff"></span>决策主线</div>
      <el-menu-item index="/market-overview">
        <el-icon><TrendCharts /></el-icon>
        <span>组合总览</span>
      </el-menu-item>
      <el-menu-item index="/holdings">
        <el-icon><Wallet /></el-icon>
        <span>持仓分析</span>
      </el-menu-item>
      <el-menu-item index="/strategy/signals">
        <el-icon><DataLine /></el-icon>
        <span>操作建议</span>
      </el-menu-item>
      <el-menu-item index="/watchlist">
        <el-icon><Star /></el-icon>
        <span>自选股跟踪</span>
      </el-menu-item>
      <el-menu-item index="/stock-pool">
        <el-icon><Aim /></el-icon>
        <span>估值选股</span>
      </el-menu-item>
      <el-menu-item index="/rps-screener">
        <el-icon><DataAnalysis /></el-icon>
        <span>RPS强度选股</span>
      </el-menu-item>
      <el-menu-item index="/t-trading">
        <el-icon><TrendCharts /></el-icon>
        <span>做T分析</span>
      </el-menu-item>
      <el-menu-item index="/account-overview">
        <el-icon><Grid /></el-icon>
        <span>账户总览</span>
      </el-menu-item>

      <!-- ── 数据管理 ── -->
      <div class="menu-group-title"><span class="group-dot" style="background:#48484a"></span>数据管理</div>
      <el-sub-menu index="/account-data">
        <template #title>
          <el-icon><FolderOpened /></el-icon>
          <span>账户数据</span>
        </template>
        <el-menu-item index="/data-center/import-flow">
          <el-icon><Upload /></el-icon>
          <span>账单录入</span>
        </el-menu-item>
        <el-menu-item index="/capital-flows">
          <el-icon><Money /></el-icon>
          <span>资金流水</span>
        </el-menu-item>
        <el-menu-item index="/archived">
          <el-icon><Box /></el-icon>
          <span>已清仓归档</span>
        </el-menu-item>
      </el-sub-menu>
      <el-sub-menu index="/data-center">
        <template #title>
          <el-icon><DataLine /></el-icon>
          <span>基础数据</span>
        </template>
        <el-menu-item index="/data-center/market-etl">
          <el-icon><DataLine /></el-icon>
          <span>行情与财务</span>
        </el-menu-item>
        <el-menu-item index="/data-center/industry">
          <el-icon><Grid /></el-icon>
          <span>行业分类</span>
        </el-menu-item>
        <el-menu-item index="/data-center/industry-valuation">
          <el-icon><Histogram /></el-icon>
          <span>行业估值</span>
        </el-menu-item>
      </el-sub-menu>

      <!-- ── 策略工具（可折叠） ── -->
      <el-sub-menu index="/strategy-tools">
        <template #title>
          <el-icon><Histogram /></el-icon>
          <span>策略工具</span>
        </template>
        <el-menu-item index="/portfolio">
          <el-icon><PieChart /></el-icon>
          <span>投资组合</span>
        </el-menu-item>
        <el-menu-item index="/backtest">
          <el-icon><Histogram /></el-icon>
          <span>回测中心</span>
        </el-menu-item>
        <el-menu-item index="/strategy/config">
          <el-icon><Setting /></el-icon>
          <span>策略配置</span>
        </el-menu-item>
      </el-sub-menu>

      <!-- ── 系统 ── -->
      <div class="menu-group-title"><span class="group-dot" style="background:#48484a"></span>系统</div>
      <el-menu-item index="/accounts-manage">
        <el-icon><User /></el-icon>
        <span>账户管理</span>
      </el-menu-item>
      <el-menu-item index="/brokers">
        <el-icon><Setting /></el-icon>
        <span>券商管理</span>
      </el-menu-item>
      <el-menu-item index="/system-settings">
        <el-icon><Tools /></el-icon>
        <span>系统设置</span>
      </el-menu-item>
      <div class="sidebar-action">
          <button type="button" class="sponsor-entry-btn" @click="openSponsorDialog">
              <span class="sponsor-heart" aria-hidden="true">♡</span>
              <span>赞助支持</span>
          </button>
          <div class="theme-switcher" role="group" aria-label="主题切换">
              <button
                v-for="opt in themeOptions"
                :key="opt.value"
                type="button"
                class="theme-icon-btn"
                :class="{ active: currentTheme === opt.value }"
                :title="opt.title"
                :aria-label="opt.title"
                :aria-pressed="currentTheme === opt.value"
                @click="setTheme(opt.value)"
              >
                <el-icon><component :is="opt.icon" /></el-icon>
              </button>
          </div>
          <div class="status-container" v-if="dataDate || dbDate">
              <div class="status-text" v-if="dataDate">估值更新 {{ dataDate }}</div>
              <div class="status-text" v-if="dbDate">行情入库 {{ dbDate }}</div>
          </div>
      </div>

    </el-menu>

    <el-dialog
      v-model="sponsorDialogVisible"
      title="赞助支持 InvestPro"
      width="420px"
      append-to-body
      destroy-on-close
    >
      <p class="sponsor-intro">
        InvestPro 是完全免费开源的本地投资分析与账单管理工具。如果它对你的个人研究有帮助，欢迎自愿请作者喝杯咖啡，支持项目持续维护。
      </p>
      <div class="sponsor-single">
        <div class="sponsor-card">
          <div class="sponsor-card-title is-wechat">微信赞赏码</div>
          <img
            v-if="!wechatQrMissing"
            src="/sponsor/wechat.png"
            alt="Invest.Pro赞赏码"
            class="sponsor-qr-img"
            @error="wechatQrMissing = true"
          />
          <div v-else class="sponsor-qr-placeholder">
            尚未配置二维码<br />
            <code>public/sponsor/wechat.png</code>
          </div>
        </div>
      </div>
      <div class="sponsor-disclaimer">
        <strong>免责与合规声明：</strong>本工具仅供个人账单管理与公开市场数据分析研究，不构成任何证券投资建议。赞助完全自愿、无任何对价，不附带功能解锁特权或任何形式的投资咨询服务。
      </div>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, ref, onMounted, onUnmounted } from 'vue'
import { useRoute } from 'vue-router'
import { DataLine, DataAnalysis, PieChart, TrendCharts, Wallet, Setting, User, Box, Tools, Aim, Money, Upload, Grid, Histogram, Star, FolderOpened, Sunny, Moon, Monitor } from '@element-plus/icons-vue'
import api from '../api'
import { settingsService } from '../services/settings'

type ThemeMode = 'light' | 'dark' | 'system'

const themeOptions: Array<{ value: ThemeMode; label: string; title: string; icon: any }> = [
  { value: 'light', label: '浅色', title: '浅色主题', icon: Sunny },
  { value: 'dark', label: '深色', title: '深色主题', icon: Moon },
  { value: 'system', label: '自动', title: '跟随系统主题', icon: Monitor },
]

const route = useRoute()
const activePath = computed(() => {
  if (route.path.startsWith('/system-settings/')) return '/system-settings'
  return route.path
})

const dataDate = ref('')
const dbDate = ref('')
const currentTheme = ref<ThemeMode>((localStorage.getItem('invest-theme') as ThemeMode) || 'light')
const sponsorDialogVisible = ref(false)
const wechatQrMissing = ref(false)

const openSponsorDialog = () => {
  wechatQrMissing.value = false
  sponsorDialogVisible.value = true
}
let mediaQuery: MediaQueryList | null = null

const applyThemeDom = (mode: ThemeMode) => {
  const html = document.documentElement
  let resolved: 'light' | 'dark' = mode === 'system'
    ? (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light')
    : mode
  html.setAttribute('data-theme', resolved)
  if (resolved === 'dark') html.classList.add('dark')
  else html.classList.remove('dark')
}

const handleSystemThemeChange = () => {
  if (currentTheme.value === 'system') {
    applyThemeDom('system')
  }
}

const setTheme = (mode: ThemeMode) => {
  currentTheme.value = mode
  localStorage.setItem('invest-theme', mode)
  applyThemeDom(mode)
  settingsService.update('theme', mode).catch(() => {})
}

const checkStatus = async () => {
    try {
        const res = await api.get('/api/system/status')
        if (res.data.data_date) dataDate.value = res.data.data_date
        if (res.data.db_date) dbDate.value = res.data.db_date
    } catch (e) {
        // ignore
    }
}

onMounted(() => {
    checkStatus()
    applyThemeDom(currentTheme.value)
    if (typeof window !== 'undefined' && window.matchMedia) {
      mediaQuery = window.matchMedia('(prefers-color-scheme: dark)')
      mediaQuery.addEventListener?.('change', handleSystemThemeChange)
    }
})

onUnmounted(() => {
    mediaQuery?.removeEventListener?.('change', handleSystemThemeChange)
})
</script>

<style scoped>
.sidebar {
    height: 100%;
    display: flex;
    flex-direction: column;
    overflow-y: auto;
}

/* ── Brand ── */
.brand-area {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 20px 20px 12px;
}

/* Liquid Glass brand icon */
.brand-icon {
    width: 36px;
    height: 36px;
    border-radius: 8px;
    background: rgba(255, 255, 255, 0.08);
    border: 1px solid rgba(255, 255, 255, 0.10);
    backdrop-filter: blur(10px);
    -webkit-backdrop-filter: blur(10px);
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
}

.brand-text {
    display: flex;
    flex-direction: column;
}

.brand-name {
    font-size: 16px;
    font-weight: 600;
    letter-spacing: -0.02em;
    color: var(--text-color);
}

.brand-sub {
    font-size: 11px;
    color: var(--text-secondary);
    opacity: 0.7;
}

/* ── Menu ── */
.custom-menu {
    border-right: none;
    flex: 1;
    padding-top: 4px;
}

.menu-group-title {
    padding: 18px 24px 8px;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.08em;
    color: var(--text-muted);
    text-transform: uppercase;
    display: flex;
    align-items: center;
    gap: 6px;
}

.group-dot {
    width: 5px;
    height: 5px;
    border-radius: 50%;
    display: inline-block;
}

/* Sidebar action area blends with sidebar surface */
.sidebar-action {
    padding: 12px 14px 16px;
    margin-top: auto;
    border-top: 1px solid var(--border-color);
    background: transparent;
}

.theme-switcher {
    display: flex;
    align-items: center;
    justify-content: flex-start;
    gap: 8px;
}
.theme-icon-btn {
    width: 34px;
    height: 34px;
    padding: 0;
    border: 0;
    border-radius: 10px;
    background: transparent;
    color: var(--text-secondary);
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
    transition: background-color 0.2s ease, color 0.2s ease;
}
.theme-icon-btn:hover {
    background-color: var(--menu-hover-bg);
    color: var(--text-color);
}
.theme-icon-btn.active {
    background: var(--menu-active-bg);
    color: var(--menu-active-text);
}
.theme-icon-btn :deep(.el-icon) {
    font-size: 17px;
    margin-right: 0;
}

.status-container {
    margin-top: 10px;
    padding: 0 4px;
    display: flex;
    flex-direction: column;
    gap: 4px;
}

.status-text {
    font-size: 11px;
    color: var(--text-secondary);
    opacity: 0.7;
}

.etl-progress {
    color: var(--primary-color);
    opacity: 1;
    font-weight: 500;
}

/* ── Menu Items ── */
:deep(.el-menu-item) {
    height: 42px;
    line-height: 42px;
    margin: 2px 10px;
    border-radius: 10px;
    color: var(--text-secondary) !important;
    font-size: 14px;
    font-weight: 450;
    transition: all 0.2s ease;
    position: relative;
}

.menu-badge {
    margin-left: auto;
    min-width: 18px;
    height: 18px;
    padding: 0 6px;
    border-radius: 999px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    background: #ef4444;
    color: #fff;
    font-size: 11px;
    font-weight: 700;
    line-height: 1;
    box-shadow: 0 4px 10px rgba(239, 68, 68, 0.28);
}

/* Active item: macOS Tahoe Liquid Glass — blue tinted pill, blue text, NO dark bg, NO left border */
:deep(.el-menu-item.is-active) {
    background: var(--menu-active-bg) !important;
    color: var(--menu-active-text) !important;
    font-weight: 600;
}

:deep(.el-menu-item.is-active .el-icon) {
    color: var(--menu-active-text) !important;
}

:deep(.el-menu-item:hover) {
    background-color: var(--menu-hover-bg) !important;
    color: var(--text-color) !important;
}

:deep(.el-icon) {
    font-size: 17px;
    margin-right: 10px;
}

:deep(.el-sub-menu__title) {
    height: 42px;
    line-height: 42px;
    margin: 2px 10px;
    border-radius: 10px;
    color: var(--text-secondary) !important;
    font-size: 14px;
    font-weight: 450;
    transition: all 0.2s ease;
}

:deep(.el-sub-menu__title:hover) {
    background-color: var(--menu-hover-bg) !important;
    color: var(--text-color) !important;
}

:deep(.el-sub-menu .el-menu-item) {
    padding-left: 40px !important;
    height: 38px;
    line-height: 38px;
}

:deep(.el-sub-menu.is-active > .el-sub-menu__title) {
    color: var(--menu-active-text) !important;
    font-weight: 600;
}

/* ── Redesigned Sub-menu Chevron (SF Symbols / Lucide style) ── */
:deep(.el-sub-menu__title .el-sub-menu__icon-arrow) {
    right: 12px;
    width: 14px;
    height: 14px;
    margin-top: -7px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    color: var(--text-muted);
    opacity: 0.65;
    transform: rotate(0deg);
    transition: transform 0.22s cubic-bezier(0.2, 0.8, 0.2, 1), opacity 0.15s ease, color 0.15s ease;
}

:deep(.el-sub-menu__title .el-sub-menu__icon-arrow svg) {
    display: none;
}

:deep(.el-sub-menu__title .el-sub-menu__icon-arrow::before) {
    content: '';
    width: 13px;
    height: 13px;
    background-color: currentColor;
    -webkit-mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2.1' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m9 18 6-6-6-6'/%3E%3C/svg%3E");
    mask-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='black' stroke-width='2.1' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='m9 18 6-6-6-6'/%3E%3C/svg%3E");
    -webkit-mask-repeat: no-repeat;
    mask-repeat: no-repeat;
    -webkit-mask-position: center;
    mask-position: center;
    -webkit-mask-size: contain;
    mask-size: contain;
}

:deep(.el-sub-menu__title:hover .el-sub-menu__icon-arrow) {
    color: var(--text-color);
    opacity: 0.95;
}

:deep(.el-sub-menu.is-opened > .el-sub-menu__title .el-sub-menu__icon-arrow) {
    transform: rotate(90deg);
    color: var(--text-secondary);
    opacity: 0.9;
}

:deep(.el-sub-menu.is-active > .el-sub-menu__title .el-sub-menu__icon-arrow) {
    color: var(--menu-active-text);
    opacity: 0.95;
}

.sponsor-entry-btn {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    padding: 6px 10px;
    margin-bottom: 8px;
    border-radius: 8px;
    border: 1px solid var(--border-color);
    background: transparent;
    color: var(--text-secondary);
    font-size: 12.5px;
    cursor: pointer;
    transition: all 0.2s ease;
}

.sponsor-entry-btn:hover {
    color: var(--text-color);
    border-color: var(--primary-color);
    background: var(--primary-glow);
}

.sponsor-heart {
    color: #ef4444;
    font-size: 13px;
}

.sponsor-intro {
    margin: 0 0 16px;
    font-size: 13px;
    line-height: 1.65;
    color: var(--text-secondary);
}

.sponsor-single {
    display: flex;
    justify-content: center;
    margin-bottom: 16px;
}

.sponsor-card {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 10px;
    padding: 16px 24px;
    border-radius: 10px;
    border: 1px solid var(--border-color);
    background: rgba(128, 128, 128, 0.04);
}

.sponsor-card-title {
    font-size: 13px;
    font-weight: 600;
}

.sponsor-card-title.is-wechat {
    color: #16a34a;
}

.sponsor-card-caption {
    font-size: 13px;
    font-weight: 500;
    color: var(--text-color);
}

.sponsor-qr-img {
    width: 260px;
    height: 260px;
    object-fit: contain;
    border-radius: 10px;
    background: #fff;
}

.sponsor-qr-placeholder {
    width: 260px;
    height: 260px;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    text-align: center;
    border-radius: 8px;
    border: 1px dashed var(--border-color);
    font-size: 12px;
    line-height: 1.6;
    color: var(--text-secondary);
    padding: 12px;
}

.sponsor-disclaimer {
    padding: 10px 12px;
    border-radius: 8px;
    background: rgba(217, 119, 6, 0.08);
    border: 1px solid rgba(217, 119, 6, 0.25);
    font-size: 12px;
    line-height: 1.6;
    color: var(--text-secondary);
}
</style>
