import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { defineComponent } from 'vue'
import { mount } from '@vue/test-utils'
import { isShanghaiIpoBannerWindow } from '../utils/date'
import { useIpoToday } from './useIpoToday'
import api from '../api'

vi.mock('../api', () => ({
  default: {
    get: vi.fn(),
  },
}))

const flushPromises = async () => {
  await Promise.resolve()
  await Promise.resolve()
}

const mountConsumer = () => {
  let exposed!: ReturnType<typeof useIpoToday>
  const Wrapper = defineComponent({
    setup() {
      exposed = useIpoToday()
      return {}
    },
    template: '<div />',
  })
  const wrapper = mount(Wrapper)
  return { wrapper, exposed }
}

describe('isShanghaiIpoBannerWindow', () => {
  it('returns true only between 09:30 and 15:00 Beijing time (exclusive of 15:00)', () => {
    expect(isShanghaiIpoBannerWindow(new Date('2026-11-23T00:00:00+08:00'))).toBe(false)
    expect(isShanghaiIpoBannerWindow(new Date('2026-11-23T09:29:59+08:00'))).toBe(false)
    expect(isShanghaiIpoBannerWindow(new Date('2026-11-23T09:30:00+08:00'))).toBe(true)
    expect(isShanghaiIpoBannerWindow(new Date('2026-11-23T12:00:00+08:00'))).toBe(true)
    expect(isShanghaiIpoBannerWindow(new Date('2026-11-23T14:59:59+08:00'))).toBe(true)
    expect(isShanghaiIpoBannerWindow(new Date('2026-11-23T15:00:00+08:00'))).toBe(false)
    expect(isShanghaiIpoBannerWindow(new Date('2026-11-23T15:01:00+08:00'))).toBe(false)
    // UTC 01:30 == Beijing 09:30, UTC 07:00 == Beijing 15:00
    expect(isShanghaiIpoBannerWindow(new Date('2026-11-23T01:30:00Z'))).toBe(true)
    expect(isShanghaiIpoBannerWindow(new Date('2026-11-23T07:00:00Z'))).toBe(false)
  })
})

describe('useIpoToday', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    vi.mocked(api.get).mockResolvedValue({
      data: {
        status: 'success',
        data: [{ ts_code: '688001.SH', name: '测试新股' }],
      },
    } as any)
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.clearAllMocks()
  })

  it('shows banner during 09:30-15:00 Beijing time and hides automatically after 15:00', async () => {
    vi.setSystemTime(new Date('2026-11-23T14:59:50+08:00'))
    const { wrapper, exposed } = mountConsumer()
    await flushPromises()

    expect(exposed.ipoTodayCount.value).toBe(1)
    expect(exposed.showIpoBanner.value).toBe(true)

    vi.advanceTimersByTime(15 * 1000)
    expect(exposed.ipoTodayCount.value).toBe(1)
    expect(exposed.showIpoBanner.value).toBe(false)

    wrapper.unmount()
  })

  it('hides banner before 09:30 Beijing time and shows automatically at 09:30', async () => {
    vi.setSystemTime(new Date('2026-11-23T09:29:50+08:00'))
    const { wrapper, exposed } = mountConsumer()
    await flushPromises()

    expect(exposed.ipoTodayCount.value).toBe(1)
    expect(exposed.showIpoBanner.value).toBe(false)

    vi.advanceTimersByTime(15 * 1000)
    expect(exposed.showIpoBanner.value).toBe(true)

    wrapper.unmount()
  })
})
