import { computed } from 'vue'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import {
  holdingsService,
  holdingsRevision,
  strategyRevision,
  watchlistRevision,
  getAccountRevision,
  notifyHoldingsChanged,
  notifyStrategyChanged,
  notifyWatchlistChanged,
} from './holdings'

const mocks = vi.hoisted(() => ({ get: vi.fn() }))
vi.mock('../api', () => ({ default: mocks }))

function deferred<T>() {
  let resolve!: (val: T) => void
  let reject!: (err: any) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

describe('holdingsService cache isolation and generation safety', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    holdingsService.invalidateHoldingsCache()
  })

  it('does not reuse stale inflight request after invalidate + force=true, and blocks stale response from poisoning cache', async () => {
    const d1 = deferred<any>()
    const d2 = deferred<any>()
    mocks.get
      .mockReturnValueOnce(d1.promise)
      .mockReturnValueOnce(d2.promise)

    const p1 = holdingsService.analyzeHoldings('A-01')
    holdingsService.invalidateHoldingsCache('A-01')
    const p2 = holdingsService.analyzeHoldings('A-01', { force: true })

    expect(mocks.get).toHaveBeenCalledTimes(2)

    // New request finishes first with updated holdings
    d2.resolve({ data: { status: 'success', cash_balance: 50000, holdings: [{ ts_code: '600519.SH', quantity: 200 }] } })
    const res2 = await p2
    expect(res2.data.cash_balance).toBe(50000)

    // Old inflight request finishes later with stale data; must NOT overwrite cache
    d1.resolve({ data: { status: 'success', cash_balance: 10000, holdings: [{ ts_code: '600519.SH', quantity: 100 }] } })
    await p1

    const res3 = await holdingsService.analyzeHoldings('A-01')
    expect(mocks.get).toHaveBeenCalledTimes(2)
    expect(res3.data.cash_balance).toBe(50000)
    expect(res3.data.holdings[0].quantity).toBe(200)
  })

  it('returns deep-cloned snapshots so consumer mutations do not pollute shared cache', async () => {
    mocks.get.mockResolvedValueOnce({
      data: {
        status: 'success',
        holdings: [
          { ts_code: '000001.SZ', price: 10.0 },
          { ts_code: '600519.SH', price: 1500.0 },
        ],
      },
    })

    const r1 = await holdingsService.analyzeHoldings('A-02')
    r1.data.holdings.reverse()
    r1.data.holdings[0].price = 9999.0

    const r2 = await holdingsService.analyzeHoldings('A-02')
    expect(r2.data.holdings[0].ts_code).toBe('000001.SZ')
    expect(r2.data.holdings[0].price).toBe(10.0)
    expect(r2.data.holdings[1].price).toBe(1500.0)
  })

  it('increments account/global holdings, strategy and watchlist revisions reactively across consecutive updates', () => {
    const prevGlobal = holdingsRevision.value
    const prevStrategy = strategyRevision.value
    const prevWatchlist = watchlistRevision.value
    const reactiveRev = computed(() => getAccountRevision('A-reactive'))

    expect(reactiveRev.value).toBe(prevGlobal)
    notifyHoldingsChanged('A-reactive')
    expect(holdingsRevision.value).toBe(prevGlobal + 1)
    expect(reactiveRev.value).toBe(prevGlobal + 1)

    // Second consecutive change on the SAME account must stay reactive
    notifyHoldingsChanged('A-reactive')
    expect(holdingsRevision.value).toBe(prevGlobal + 2)
    expect(reactiveRev.value).toBe(prevGlobal + 2)

    // Global change must also propagate reactively to already-initialized account keys
    notifyHoldingsChanged()
    expect(reactiveRev.value).toBe(prevGlobal + 3)

    notifyStrategyChanged()
    expect(strategyRevision.value).toBe(prevStrategy + 1)

    notifyWatchlistChanged()
    expect(watchlistRevision.value).toBe(prevWatchlist + 1)
  })
})
