/**
 * Holdings analysis API service
 *
 * 带按账户维度：
 * 1. generation 版本号控制（invalidate / force 时作废旧在途请求，杜绝旧回包覆盖新缓存）
 * 2. 并发单飞去重（同 generation 内共享一次网络请求）
 * 3. 深拷贝快照隔离（每个消费者获得独立 data 副本，原地排序/行情改价绝不污染缓存）
 * 4. 跨页业务变更版本号（holdingsRevision / strategyRevision），供 keep-alive 页面激活时按需刷新
 */
import type { AxiosResponse } from 'axios'
import { reactive, ref } from 'vue'
import api from '../api'

const HOLDINGS_CACHE_TTL_MS = 20_000

interface CacheEntry {
    ts: number
    gen: number
    response: AxiosResponse<any>
}

interface InflightEntry {
    gen: number
    promise: Promise<AxiosResponse<any>>
}

const _cache = new Map<string, CacheEntry>()
const _inflight = new Map<string, InflightEntry>()
const _generations = new Map<string, number>()

/** 全局业务变更版本号（交易/调成本/删除/归档/导入/重建后递增） */
export const holdingsRevision = ref(0)
/** 按账户细分的响应式业务变更版本号 */
const _accountRevisions = reactive<Record<string, number>>({})
/** 策略参数变更版本号（系统设置保存策略参数后递增） */
export const strategyRevision = ref(0)
/** 自选股清单变更版本号（添加/导入/编辑/删除自选后递增） */
export const watchlistRevision = ref(0)

function getGeneration(accountId: string): number {
    return _generations.get(accountId) ?? 0
}

function bumpGeneration(accountId?: string) {
    if (accountId) {
        _generations.set(accountId, getGeneration(accountId) + 1)
    } else {
        const keys = new Set<string>([
            ..._generations.keys(),
            ..._cache.keys(),
            ..._inflight.keys(),
        ])
        for (const k of keys) {
            _generations.set(k, getGeneration(k) + 1)
        }
    }
}

function clonePayload<T>(data: T): T {
    if (data === null || data === undefined || typeof data !== 'object') return data
    try {
        if (typeof structuredClone === 'function') {
            return structuredClone(data)
        }
    } catch {
        // Fallback for non-cloneable reactive proxies
    }
    return JSON.parse(JSON.stringify(data))
}

function cloneResponse(res: AxiosResponse<any>): AxiosResponse<any> {
    return {
        ...res,
        data: clonePayload(res.data),
    }
}

function fetchHoldingsRaw(accountId: string, reqGen: number): Promise<AxiosResponse<any>> {
    const existing = _inflight.get(accountId)
    if (existing && existing.gen === reqGen) {
        return existing.promise.then(cloneResponse)
    }

    const req = api
        .get(`/api/analysis/holdings/${encodeURIComponent(accountId)}`)
        .then((res) => {
            const snapshot = cloneResponse(res)
            // 仅当该请求仍属于当前最新版本时才写入共享缓存，防止旧在途请求污染新数据
            if (getGeneration(accountId) === reqGen) {
                _cache.set(accountId, { ts: Date.now(), gen: reqGen, response: snapshot })
            }
            return snapshot
        })
        .finally(() => {
            const cur = _inflight.get(accountId)
            if (cur && cur.gen === reqGen) {
                _inflight.delete(accountId)
            }
        })

    _inflight.set(accountId, { gen: reqGen, promise: req })
    return req.then(cloneResponse)
}

export function getAccountRevision(accountId?: string): number {
    const globalRev = holdingsRevision.value
    if (!accountId) return globalRev
    return _accountRevisions[accountId] ?? globalRev
}

export function notifyHoldingsChanged(accountId?: string) {
    holdingsService.invalidateHoldingsCache(accountId)
    const nextRev = holdingsRevision.value + 1
    holdingsRevision.value = nextRev
    if (accountId) {
        _accountRevisions[accountId] = nextRev
    } else {
        for (const k of Object.keys(_accountRevisions)) {
            _accountRevisions[k] = nextRev
        }
    }
}

export function notifyStrategyChanged() {
    strategyRevision.value += 1
}

export function notifyWatchlistChanged() {
    watchlistRevision.value += 1
}

export const holdingsService = {
    /**
     * 获取账户持仓分析（20s 跨页共享缓存 + 同版本单飞去重 + 深拷贝隔离；force=true 递增版本发起新请求）
     */
    analyzeHoldings: (accountId: string, options?: { force?: boolean }): Promise<AxiosResponse<any>> => {
        if (!accountId) return api.get(`/api/analysis/holdings/${encodeURIComponent(accountId)}`)
        if (options?.force) {
            bumpGeneration(accountId)
            _cache.delete(accountId)
            _inflight.delete(accountId)
            return fetchHoldingsRaw(accountId, getGeneration(accountId))
        }
        const curGen = getGeneration(accountId)
        const hit = _cache.get(accountId)
        if (hit && hit.gen === curGen && Date.now() - hit.ts < HOLDINGS_CACHE_TTL_MS) {
            return Promise.resolve(cloneResponse(hit.response))
        }
        return fetchHoldingsRaw(accountId, curGen)
    },
    /** 交易/调成本/删除/归档/导入/重建后调用，作废对应账户或全量缓存与在途请求 */
    invalidateHoldingsCache: (accountId?: string) => {
        bumpGeneration(accountId)
        if (accountId) {
            _cache.delete(accountId)
            _inflight.delete(accountId)
        } else {
            _cache.clear()
            _inflight.clear()
        }
    },
    getMarketOverview: () => api.get('/api/analysis/market-overview'),
    analyzeDividends: (accountId: string) => api.get(`/api/analysis/dividends/${encodeURIComponent(accountId)}`),
}
