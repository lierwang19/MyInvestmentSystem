import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import 'element-plus/dist/index.css'
import 'element-plus/theme-chalk/dark/css-vars.css' // Import Dark Mode vars
import * as ElementPlusIconsVue from '@element-plus/icons-vue'
import App from './App.vue'
import router from './router'
import './style.css' // Global styles

  // Apply saved theme immediately to prevent flash
  ; (() => {
    const saved = localStorage.getItem('invest-theme') || 'light'
    let resolved = saved
    if (saved === 'system') {
      resolved = window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'
    }
    const html = document.documentElement
    html.setAttribute('data-theme', resolved)
    if (resolved === 'dark') {
      html.classList.add('dark')
    } else {
      html.classList.remove('dark')
    }
    // 恢复已保存的字号偏好（与 AppearanceSettings.applyFontSize 的映射保持一致）
    const savedFontSize = localStorage.getItem('invest-font-size')
    if (savedFontSize) {
      html.style.fontSize = savedFontSize === 'large' ? '18px' : '14px'
    }
  })()

const app = createApp(App)
const pinia = createPinia()

for (const [key, component] of Object.entries(ElementPlusIconsVue)) {
  app.component(key, component)
}

import i18n from './i18n'

const CHUNK_RELOAD_KEY = 'mis_chunk_reload_build'

const reloadOnceForStaleChunk = () => {
  const entryScript = document.querySelector('script[type="module"]') as HTMLScriptElement | null
  const buildMarker = entryScript?.src || window.location.pathname
  try {
    if (sessionStorage.getItem(CHUNK_RELOAD_KEY) === buildMarker) return
    sessionStorage.setItem(CHUNK_RELOAD_KEY, buildMarker)
  } catch {
    // Cannot persist one-shot guard; do not reload to avoid an infinite reload loop.
    return
  }
  window.location.reload()
}

window.addEventListener('vite:preloadError', (event) => {
  event.preventDefault()
  reloadOnceForStaleChunk()
})

router.onError((error) => {
  const msg = String((error as any)?.message || error || '')
  if (
    msg.includes('Failed to fetch dynamically imported module') ||
    msg.includes('Importing a module script failed') ||
    msg.includes('error loading dynamically imported module')
  ) {
    reloadOnceForStaleChunk()
  }
})

app.use(pinia) // Register Pinia
app.use(i18n)  // Register i18n
app.use(ElementPlus)
app.use(router)
app.mount('#app')
