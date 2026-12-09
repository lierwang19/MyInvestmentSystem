import { computed, onMounted, onUnmounted, ref } from 'vue'
import api from '../api'
import { isShanghaiIpoBannerWindow } from '../utils/date'

const ipoTodayItems = ref<any[]>([])
const loading = ref(false)
const isBannerWindow = ref(isShanghaiIpoBannerWindow())
let pollTimer: ReturnType<typeof setTimeout> | null = null
let windowCheckTimer: ReturnType<typeof setInterval> | null = null
let subscriberCount = 0

const updateBannerWindow = () => {
  isBannerWindow.value = isShanghaiIpoBannerWindow()
}

const onVisibilityChange = () => {
  if (typeof document !== 'undefined' && !document.hidden) {
    updateBannerWindow()
  }
}

const scheduleNextPoll = () => {
  if (pollTimer) clearTimeout(pollTimer)
  if (subscriberCount > 0) {
    pollTimer = setTimeout(fetchIpoToday, 5 * 60 * 1000)
  }
}

const fetchIpoToday = async () => {
  updateBannerWindow()
  loading.value = true
  try {
    const res = await api.get('/api/ipo/today')
    const data = res.data?.data
    ipoTodayItems.value = Array.isArray(data) ? data : []
  } catch (e) {
    ipoTodayItems.value = []
  } finally {
    loading.value = false
    scheduleNextPoll()
  }
}

export function useIpoToday() {
  onMounted(() => {
    subscriberCount += 1
    if (subscriberCount === 1) {
      updateBannerWindow()
      windowCheckTimer = setInterval(updateBannerWindow, 15 * 1000)
      if (typeof document !== 'undefined') {
        document.addEventListener('visibilitychange', onVisibilityChange)
      }
      fetchIpoToday()
    }
  })

  onUnmounted(() => {
    subscriberCount = Math.max(0, subscriberCount - 1)
    if (subscriberCount === 0) {
      if (pollTimer) {
        clearTimeout(pollTimer)
        pollTimer = null
      }
      if (windowCheckTimer) {
        clearInterval(windowCheckTimer)
        windowCheckTimer = null
      }
      if (typeof document !== 'undefined') {
        document.removeEventListener('visibilitychange', onVisibilityChange)
      }
    }
  })

  return {
    ipoTodayItems,
    ipoTodayCount: computed(() => ipoTodayItems.value.length),
    showIpoBanner: computed(() => ipoTodayItems.value.length > 0 && isBannerWindow.value),
    loading: computed(() => loading.value),
    refresh: fetchIpoToday,
  }
}
