const SHANGHAI_TZ = 'Asia/Shanghai'
const IPO_BANNER_START_MINUTES = 9 * 60 + 30
const IPO_BANNER_END_MINUTES = 15 * 60

export function getShanghaiDateString(date: Date = new Date()): string {
  const parts = new Intl.DateTimeFormat(undefined, {
    timeZone: SHANGHAI_TZ,
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).formatToParts(date)

  const year = parts.find((part) => part.type === 'year')?.value
  const month = parts.find((part) => part.type === 'month')?.value
  const day = parts.find((part) => part.type === 'day')?.value

  if (!year || !month || !day) {
    throw new Error('Failed to format Shanghai date')
  }

  return `${year}-${month}-${day}`
}

export function getShanghaiMinutesOfDay(date: Date = new Date()): number {
  const parts = new Intl.DateTimeFormat('en-US', {
    timeZone: SHANGHAI_TZ,
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(date)

  const hour = Number(parts.find((part) => part.type === 'hour')?.value)
  const minute = Number(parts.find((part) => part.type === 'minute')?.value)

  if (!Number.isFinite(hour) || !Number.isFinite(minute)) {
    throw new Error('Failed to format Shanghai time')
  }

  return hour * 60 + minute
}

export function isShanghaiIpoBannerWindow(date: Date = new Date()): boolean {
  const minutes = getShanghaiMinutesOfDay(date)
  return minutes >= IPO_BANNER_START_MINUTES && minutes < IPO_BANNER_END_MINUTES
}
